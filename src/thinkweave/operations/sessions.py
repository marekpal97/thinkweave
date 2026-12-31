"""Sessions as the hooks and ``weave start`` both open them.

The SessionStart hook and ``weave start`` serve one startup context, built by
:func:`startup_context`, and write one shape of session note
(:func:`create_session_note`). The rest is for a session that no hook records:
``weave start`` opens it under a key of its own, and :func:`current_session`
finds it again for the commands that follow.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from thinkweave.core import harness, vault_git
from thinkweave.core.buffer import (
    append_event,
    buffer_path,
    record_model,
    session_model,
    started_path,
)
from thinkweave.core.config import Config
from thinkweave.core.events import hook_prompt
from thinkweave.core.schemas import NoteType
from thinkweave.core.vault import (
    VaultManager,
    find_session_note_by_source,
    indexed_session_path,
    read_session_fm,
)

#: Names the session that this shell works in, for products that keep an
#: environment between commands.
SESSION_ENV = "THINKWEAVE_SESSION"

#: ``lifecycle`` of the startup event that ``weave start`` writes. A hook writes
#: the harness's own word there.
STARTED = "weave-start"

#: A session that nothing was logged to for this long is no longer the one that
#: an unnamed command means. It stays open under its name.
IDLE_SECONDS = 24 * 3600


class SessionError(RuntimeError):
    """The session to use is unknown or not clear; the message says what to do."""


class UnclearSession(SessionError):
    """The command names no session, and several fit."""


# --- The startup context ---


@dataclass(frozen=True)
class Startup:
    """What a session is served when it starts, and the event that records it."""

    text: str
    guard: str
    """The part of ``text`` that warns about notes whose memory went stale."""
    event: dict
    guard_error: Exception | None = None


def startup_context(
    cfg: Config, project: str, cap_chars: int | None, *, prior_ids: Iterable[str] = ()
) -> Startup:
    """The startup context of ``project`` under the ``[context.startup]`` settings.

    ``cap_chars`` is what the harness shows inline; the budget is that less the
    room the guard needs, unless the settings name a budget. ``prior_ids`` are
    notes this session was served before, which the guard covers too.
    """
    from thinkweave.operations.retrieval_log import parse_returned_ids
    from thinkweave.retrieval.context import (
        CHARS_PER_TOKEN,
        build_project_context,
        serving_plan,
    )

    plan = serving_plan(cfg)
    budget_chars = plan.startup_budget_chars(cap_chars)
    payload = build_project_context(
        cfg,
        project,
        sections=plan.startup_sections(),
        budget_tokens=max(budget_chars // CHARS_PER_TOKEN, 1),
        omit_empty=True,
    )
    # Read before the guard goes on top: its links name notes already served.
    served_ids = parse_returned_ids(payload)

    # Not a dump of the memory seam: a short guard, and only when a note served
    # here is the twin of a memory flagged stale or diverged.
    guard, guard_error = "", None
    try:
        from thinkweave.synthesis.memory_seam import session_guard_section

        guard = session_guard_section(cfg, sorted({*served_ids, *prior_ids}))
    except Exception as exc:
        guard_error = exc

    # The guard rides on top: it corrects notes the model is about to rely on.
    text = f"{guard}\n{payload}" if guard else payload
    if not payload.strip() and not guard:
        text = ""
    event = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "type": "startup",
        "returned_ids": served_ids,
        "token_est": len(payload) // CHARS_PER_TOKEN,
        "disposition": "served_full",
        # The payload budget in force, in chars (#353).
        "cap": budget_chars,
        # Chars served: payload and guard.
        "bytes": len(text),
    }
    return Startup(text, guard, event, guard_error)


# --- Opening a session ---


def create_session_note(
    vm: VaultManager,
    project: str,
    *,
    source_session: str,
    harness: str,
    harness_session: str = "",
    model: str = "",
    logical_session: str = "",
) -> Path:
    """Write the note of a session that just began. The caller indexes it."""
    fields = {
        "source_session": source_session,
        "harness": harness,
        "harness_session": harness_session,
        "model": model,
        "logical_session": logical_session,
        "vault_commit": vault_git.commit(vm.root),
    }
    return vm.create_note(
        NoteType.SESSION,
        f"Session {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        project=project,
        extra_frontmatter={name: value for name, value in fields.items() if value},
    )


@dataclass(frozen=True)
class Session:
    """A session that later commands write to."""

    key: str
    harness: str = ""
    harness_session: str = ""
    """The harness's own id of the thread that ``weave start`` ran in."""
    around: str = ""
    """The thread of another product that this one was started in."""


def open_session(
    cfg: Config, project: str, *, harness_name: str, harness_session: str = "", around: str = "",
    model: str = "",
) -> Session:
    """The session for a piece of work that starts now, with its note indexed.

    When hooks already record this harness thread, that is their session. Else
    it is a new one under its own key: a thread can hold several pieces of work,
    and each is wrapped on its own.
    """
    from thinkweave.operations.verdicts import Ledger

    if harness_session and hooks_recorded(Ledger.read(cfg, harness_session).events):
        session = Session(harness_session, harness_name)
    else:
        session = Session(str(uuid.uuid4()), harness_name, harness_session, around)
        marker = started_path(cfg.weave_dir, session.key)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps(asdict(session)), encoding="utf-8")

    vm = VaultManager(config=cfg)
    vm.ensure_dirs()
    if find_session_note_by_source(vm, session.key, project) is None:
        from thinkweave.core.indexer import Indexer

        path = create_session_note(
            vm, project, source_session=session.key, harness=harness_name,
            harness_session=session.harness_session, model=model,
        )
        indexer = Indexer(config=cfg)
        try:
            indexer.index_file(path)
        finally:
            indexer.close()
    if model:
        record_model(cfg.weave_dir, session.key, model)
    return session


def provenance(
    cfg: Config, key: str, harness_name: str, *, ts: str, cwd: str, model: str = "",
    hooks: bool = True,
) -> list[dict]:
    """The events that name what a session began from: the commit of its folder
    and the manifest it runs under, with the commit of a vault in git beside it.
    Raises ``RuntimeError`` like :func:`~thinkweave.core.manifest.collect`."""
    from thinkweave.core import manifest
    from thinkweave.operations.tasks import head_sha

    stamp = {"manifest": manifest.collect(cfg, harness_name, model=model, cwd=cwd, hooks=hooks)}
    if vault := vault_git.commit(cfg.vault_root):
        stamp["vault"] = vault
    sha = head_sha(cwd)
    base = [{"ts": ts, "type": "base", "session_id": key, "hash": sha}] if sha else []
    return [*base, {"ts": ts, "type": "manifest", "session_id": key, **stamp}]


def record_startup(cfg: Config, session: Session, startup: Startup) -> None:
    """Log what ``weave start`` served, as the SessionStart hook does. In a
    session that it opened, log what the session began from too."""
    buffer = buffer_path(cfg.weave_dir, session.key)
    event = startup.event | {"lifecycle": STARTED, "surface": session.harness}
    append_event(buffer, event, harness=session.harness)
    if not started_path(cfg.weave_dir, session.key).exists():
        return
    for event in provenance(
        cfg, session.key, session.harness, ts=datetime.now(timezone.utc).isoformat(),
        cwd=os.getcwd(), model=session_model(cfg.weave_dir, session.key), hooks=False,
    ):
        append_event(buffer, event, harness=session.harness)


def hooks_recorded(events: Iterable[dict]) -> bool:
    """Whether hooks record the session with this ledger. Other commands write to
    its buffer too, so only what a hook alone writes counts."""
    return any(
        hook_prompt(event)
        or (event.get("type") == "startup" and event.get("lifecycle") != STARTED)
        for event in events
    )


def opened_by_start(events: list[dict]) -> bool:
    """Whether ``weave start`` opened the session with this ledger, and not a hook
    or an importer."""
    return any(e.get("type") == "startup" for e in events) and not hooks_recorded(events)


def started_note_id(cfg: Config, key: str) -> str:
    """The note id of a session that ``weave start`` opened; ``""`` for any other."""
    from thinkweave.operations.verdicts import Ledger

    path = indexed_session_path(cfg, key)
    if path is None or not opened_by_start(Ledger.read(cfg, key, path.parent).events):
        return ""
    return str((read_session_fm(path) or {}).get("id") or "")


# --- Finding it again ---


def current_session(cfg: Config, named: str = "") -> Session | None:
    """The open session that this command belongs to; None when there is none.

    In this order: ``named``, ``$THINKWEAVE_SESSION``, the running harness's own
    session, and the sessions ``weave start`` opened on this machine that are
    still in use. Raises :class:`SessionError` when the name is unknown, and
    :class:`UnclearSession` when several sessions fit. A product that was started
    inside another one's thread sees that thread's id, so there both fit.
    """
    started = _started(cfg)
    if named := named or os.environ.get(SESSION_ENV, ""):
        return started.get(named) or _by_name(cfg, named)

    started = {key: s for key, s in started.items() if not _idle(cfg, key)}
    harness_name, thread = harness.env_session()
    fits = [s for s in started.values() if thread and s.harness_session == thread]
    if not fits and thread and _exists(cfg, thread):
        fits = [Session(thread, harness_name)]
    if fits:
        fits += [s for s in started.values() if s.around == thread]
    # A session of another thread is not this command's.
    fits = fits or [s for s in started.values() if not (thread and s.harness_session)]
    if len(fits) > 1:
        raise UnclearSession(
            f"{len(fits)} sessions are open here. Name yours with --session or "
            f"${SESSION_ENV}:\n  " + "\n  ".join(s.key for s in fits)
        )
    return fits[0] if fits else None


def _started(cfg: Config) -> dict[str, Session]:
    """The sessions ``weave start`` opened here that no wrap has closed."""
    folder = started_path(cfg.weave_dir, "any").parent
    found = {}
    for marker in sorted(folder.glob("*")):
        try:
            session = Session(**json.loads(marker.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            continue  # closed meanwhile, or cut off while it was written
        found[session.key] = session
    return found


def _idle(cfg: Config, key: str) -> bool:
    """Whether the last thing logged to a started session is long ago."""
    times = [
        path.stat().st_mtime
        for path in (started_path(cfg.weave_dir, key), buffer_path(cfg.weave_dir, key))
        if path.exists()
    ]
    return time.time() - max(times, default=0) > IDLE_SECONDS


def _exists(cfg: Config, key: str) -> bool:
    return (
        buffer_path(cfg.weave_dir, key).exists()
        or indexed_session_path(cfg, key) is not None
    )


def _by_name(cfg: Config, named: str) -> Session:
    """A session by its key or by the id of its note."""
    path = indexed_session_path(cfg, named)
    fields = read_session_fm(path) if path else None
    if fields and fields.get("source_session"):
        return Session(str(fields["source_session"]), str(fields.get("harness") or ""))
    if buffer_path(cfg.weave_dir, named).exists():
        return Session(named)
    raise SessionError(f"there is no session {named!r} in this vault")
