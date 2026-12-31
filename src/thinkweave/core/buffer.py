"""Session event buffer I/O — append-only JSONL helpers.

The hook handler buffers Claude Code events to ``<weave_dir>/buffer/<session_id>.jsonl``
during a session; the Stop hook (and ``weave_extract``) then drain that buffer
into the session note's folder. These helpers own the file-system shape of
that buffer.

Lives in ``core/`` because both the hook surface (``surfaces/hooks``) and
the MCP surface (``surfaces/mcp/tools/extract``) need to call them, and a
``surfaces → surfaces`` import is forbidden by the layer rule.

The archive step also *partitions* the buffer into two siblings:

- ``events.jsonl`` — Write/Edit/Bash + prompt + ``turn_end`` events (the
  action stream)
- ``retrieval_log.jsonl`` — ``type: retrieval`` and ``type: startup`` events
  (the context-served stream feeding the RLVR substrate), plus ``type:
  decision`` events (System 1 verdicts, projected into ``verdicts``)

Events with no ``type`` field, or any unrecognised type, land in
``events.jsonl`` so legacy buffers and the test fixtures roundtrip
unchanged. ``retrieval_log.jsonl`` is created only when at least one
retrieval/startup event exists — keeps session folders tidy for
retrieval-free sessions.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
from pathlib import Path

# Event types that get routed to retrieval_log.jsonl rather than events.jsonl.
_RETRIEVAL_LOG_TYPES = frozenset({"retrieval", "startup", "verdict"})

#: Event type Stop writes to close a turn: its sequence, the final assistant
#: message and the files touched. Part of the action stream (``events.jsonl``).
TURN_END = "turn_end"


def buffer_path(weave_dir: Path, session_id: str) -> Path:
    """The live buffer one session's hooks append to."""
    return weave_dir / "buffer" / f"{session_id}.jsonl"


def verdicts_log_path(vault_root: Path) -> Path:
    """The vault-level log for verdict events written outside any session."""
    return vault_root / "verdicts.jsonl"


def archived_events_path(session_dir: Path) -> Path:
    """Where the archive step files a session's action and prompt events."""
    return session_dir / "events.jsonl"


def session_state_dir(weave_dir: Path, session_id: str) -> Path:
    """Per-session scratch beside the buffer, for markers with no place in it.

    Holds the hook handler's delivery receipts (one empty file per persisted
    ``delivery_id``) and its once-per-session failure markers. Lives here, not
    in ``surfaces/hooks``, because its lifetime is the buffer's: whoever
    retires the buffer retires the scratch with it.
    """
    return weave_dir / "buffer" / ".state" / session_id


def started_path(weave_dir: Path, session_id: str) -> Path:
    """Marks a session that ``weave start`` opened and nothing closed yet."""
    return weave_dir / "buffer" / ".started" / session_id


def clear_session_state(weave_dir: Path, session_id: str) -> None:
    """Drop a session's scratch dir, and its mark as an open session.
    Best-effort — never blocks the caller.

    Receipts are only meaningful while the buffer they guard is live, so
    leaving them behind would grow ``.weave/buffer`` without bound, one
    directory per session, forever.
    """
    shutil.rmtree(session_state_dir(weave_dir, session_id), ignore_errors=True)
    with contextlib.suppress(OSError):
        started_path(weave_dir, session_id).unlink()


def append_event(
    path: Path, event: dict, *, harness: str, receipts: Path | None = None
) -> bool:
    """Append one event to a session log, stamped with ``harness`` when known.

    With ``receipts``, an event whose ``delivery_id`` already has a receipt
    there is skipped. Returns True when the line was written.
    """
    if harness:
        event["harness"] = harness
    path.parent.mkdir(parents=True, exist_ok=True)
    receipt: Path | None = None
    delivery_id = event.get("delivery_id")
    if delivery_id and receipts is not None:
        receipts.mkdir(parents=True, exist_ok=True)
        receipt = receipts / hashlib.sha256(
            str(delivery_id).encode("utf-8")
        ).hexdigest()
        try:
            fd = os.open(receipt, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
        except FileExistsError:
            return False

    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception:
        if receipt is not None:
            receipt.unlink(missing_ok=True)
        raise
    return True


def record_model(weave_dir: Path, session_id: str, model: str) -> str:
    """Store the model a hook reported for this session; return the one before it.

    Returns ``""`` the first time a session reports a model.
    """
    path = _model_path(weave_dir, session_id)
    previous = session_model(weave_dir, session_id)
    if model != previous:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(model, encoding="utf-8")
    return previous


def session_model(weave_dir: Path, session_id: str) -> str:
    """The model this session's hooks last reported; ``""`` before any did."""
    try:
        return _model_path(weave_dir, session_id).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _model_path(weave_dir: Path, session_id: str) -> Path:
    """Outside :func:`session_state_dir` so the first archive keeps it: a
    model switch after turn one must still find the model it replaced.

    ponytail: one small file per session, never removed. Clear it on a
    session-end hook if the directory ever grows enough to matter.
    """
    return weave_dir / "buffer" / ".models" / session_id


def opened_here(weave_dir: Path, session_id: str) -> bool:
    """Whether this machine holds any local trace of the session."""
    return bool(session_id) and any(
        path.exists() for path in (
            buffer_path(weave_dir, session_id), session_state_dir(weave_dir, session_id),
            _model_path(weave_dir, session_id),
        )
    )


def _append_unique_lines(path: Path, lines: list[str]) -> int:
    """Append archive rows idempotently after a partial prior attempt; the
    number of rows appended.

    Reads the destination in full to do it. Session archives are bounded by
    one session's events, so the set costs about what the append does.
    """
    if not lines:
        return 0
    seen = (
        set(path.read_text(encoding="utf-8").split("\n"))
        if path.exists()
        else set()
    )
    pending = [line for line in lines if line not in seen]
    if pending:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(pending) + "\n")
    return len(pending)


def cleanup_buffer(weave_dir: Path, session_id: str) -> None:
    """Delete the buffer file, and its scratch dir, after extraction."""
    buf_file = buffer_path(weave_dir, session_id)
    buf_file.unlink(missing_ok=True)
    clear_session_state(weave_dir, session_id)


def _partition_buffer(
    buf_file: Path, *, whole_lines: bool = False
) -> tuple[list[str], list[str]]:
    """Split a live buffer into ``(action_lines, retrieval_lines)``.

    Malformed lines stay in the action catch-all, so nothing a hook wrote is
    ever dropped on the floor by the archive step. ``whole_lines`` leaves out a
    last line that is still being written.
    """
    action_lines: list[str] = []
    retrieval_lines: list[str] = []
    with open(buf_file, encoding="utf-8") as f:
        for line in f:
            if whole_lines and not line.endswith("\n"):
                break
            line = line.rstrip("\n")
            if not line:
                continue
            etype = ""
            try:
                etype = (json.loads(line) or {}).get("type", "")
            except json.JSONDecodeError:
                pass  # malformed lines stay in the action catch-all
            if etype in _RETRIEVAL_LOG_TYPES:
                retrieval_lines.append(line)
            else:
                action_lines.append(line)
    return action_lines, retrieval_lines


def mirror_buffer_events(
    weave_dir: Path, session_id: str, session_dir: Path, *, retrieval: bool = False
) -> int:
    """Copy the buffer's action/prompt lines into ``events.jsonl`` — buffer kept.

    The per-turn Stop hook's fold (``handler._fold_processed_session``) uses
    this so the session folder is current after every turn, not only after
    the first one. The live buffer is deliberately left in place: it is the
    prompt-time enrichment ledger (``operations/prompt_time_retrieval``
    dedups served ids against the *live* buffer only), so retiring it per
    turn would reset that ledger every turn. :func:`archive_buffer` still
    retires the buffer at wrap time, and its append-unique write skips every
    line already mirrored here.

    Retrieval/startup/decision lines are not mirrored — ``retrieval_log.jsonl`` is
    projected into ``context_served`` at index time and stays an archive-time
    artefact. A sync passes ``retrieval`` to copy them too: what leaves this
    machine before the wrap must hold the whole ledger. A line that is still
    being written waits for the next copy. Returns the number of lines appended.
    """
    buf_file = buffer_path(weave_dir, session_id)
    if not buf_file.exists():
        return 0
    action_lines, retrieval_lines = _partition_buffer(buf_file, whole_lines=True)
    session_dir.mkdir(parents=True, exist_ok=True)
    copied = _append_unique_lines(archived_events_path(session_dir), action_lines)
    if retrieval:
        copied += _append_unique_lines(session_dir / "retrieval_log.jsonl", retrieval_lines)
    return copied


def mirror_live_buffers(weave_dir: Path, folders: dict[str, Path]) -> None:
    """Copy both kinds of lines of every live buffer that grew since the last
    copy into its session's folder. ``folders`` maps a session to its folder."""
    for buf_file in (weave_dir / "buffer").glob("*.jsonl"):
        session_id = buf_file.stem
        session_dir = folders.get(session_id)
        if session_dir is None or not (session_dir / "session.md").exists():
            continue
        mark = session_state_dir(weave_dir, session_id) / "mirrored"
        with contextlib.suppress(FileNotFoundError):  # a wrap retired it meanwhile
            size = str(buf_file.stat().st_size)
            if mark.exists() and mark.read_text(encoding="utf-8") == size:
                continue
            mirror_buffer_events(weave_dir, session_id, session_dir, retrieval=True)
            mark.parent.mkdir(parents=True, exist_ok=True)
            mark.write_text(size, encoding="utf-8")


def archive_buffer(weave_dir: Path, session_id: str, session_dir: Path) -> None:
    """Move the buffer file into the session folder, partitioning by type.

    Action/prompt events → ``events.jsonl``.
    Retrieval, startup and verdict events → ``retrieval_log.jsonl``.

    If no retrieval/startup events are present, the function degenerates to
    the pre-RLVR behaviour: a single ``events.jsonl`` is written and the
    sibling retrieval log file is never created.
    """
    buf_file = buffer_path(weave_dir, session_id)
    if not buf_file.exists():
        clear_session_state(weave_dir, session_id)
        return

    events_dest = archived_events_path(session_dir)
    retrieval_dest = session_dir / "retrieval_log.jsonl"

    # Any failure propagates and leaves the live buffer in place. The next
    # Stop/wrap can retry; silently deleting lifecycle evidence cannot.
    action_lines, retrieval_lines = _partition_buffer(buf_file)

    session_dir.mkdir(parents=True, exist_ok=True)
    if action_lines:
        _append_unique_lines(events_dest, action_lines)
    elif not events_dest.exists():
        events_dest.touch()
    if retrieval_lines:
        _append_unique_lines(retrieval_dest, retrieval_lines)

    buf_file.unlink()
    clear_session_state(weave_dir, session_id)
