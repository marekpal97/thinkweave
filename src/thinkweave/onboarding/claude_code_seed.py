"""Seed the vault from prior Claude Code conversations.

Walks ``~/.claude/projects/<encoded-cwd>/<session-uuid>.jsonl`` files,
derives the canonical project name from each session's ``cwd`` field
(authoritative — the directory name encoding is lossy on ``_`` vs
``-``), and materialises one ``session`` note per JSONL.

This module does **not** call any LLM. Materialisation is pure
file-walk + frontmatter assembly — the note is born holding the verbatim
transcript and *no* ``processed`` flag. Synthesis (transcript → summary +
insight/decision notes + concepts) is a separate pass, run by either
backend over not-yet-``processed`` imports: inline via the keyless
``/synthesize-sessions`` skill, or in bulk via
``onboarding.enrich_batch.run_enrichment_batch`` (``--enrich``). Both
converge on ``extract_session``, so a synthesised import is the same shape
as a live ``/wrap`` session.

Idempotency: tracked via ``<cfg.weave_dir>/onboarding/claude_code.json``
(defaults to ``vault/.weave/onboarding/claude_code.json``; maps Claude Code
session UUID → vault note id + project + import ts). Re-runs skip UUIDs
already in the manifest.
"""

from __future__ import annotations

import json
from dataclasses import InitVar, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from thinkweave.core.config import Config, load_config, normalize_project
from thinkweave.core.schemas import NoteType
from thinkweave.core.vault import ImportManifest, VaultManager

DEFAULT_CC_PROJECTS_ROOT = Path.home() / ".claude" / "projects"
MANIFEST_DIR = "onboarding"
MANIFEST_NAME = "claude_code.json"
MANIFEST_ID_FIELD = "imported_uuids"


@dataclass
class ClaudeCodeSession:
    """Parsed view of one Claude Code session JSONL.

    ``turns`` is one ordered ``(role, text)`` sequence rather than a pair of
    per-role lists — the body renders straight from this order, so back-to-back
    same-role turns keep their true conversational order and can never shift
    which reply is attributed to which request.
    """

    uuid: str
    project: str
    cwd: str
    git_branch: str
    started_at: datetime | None
    ended_at: datetime | None
    turns: list[tuple[str, str]] = field(default_factory=list)
    file_path: Path | None = None
    # Legacy keyword-only construction: callers that still pass the old
    # parallel lists get them interleaved once into ``turns``; the derived
    # ``user_turns`` / ``assistant_turns`` attributes stay available for
    # read-only compatibility but are never used for rendering or pairing.
    user_turns: InitVar[list[str] | None] = None
    assistant_turns: InitVar[list[str] | None] = None

    def __post_init__(
        self, user_turns: list[str] | None, assistant_turns: list[str] | None
    ) -> None:
        if not self.turns and (user_turns or assistant_turns):
            users = user_turns or []
            assistants = assistant_turns or []
            for i in range(max(len(users), len(assistants))):
                if i < len(users):
                    self.turns.append(("user", users[i]))
                if i < len(assistants):
                    self.turns.append(("assistant", assistants[i]))
        self.user_turns = [text for role, text in self.turns if role == "user"]
        self.assistant_turns = [text for role, text in self.turns if role == "assistant"]

    @property
    def turn_count(self) -> int:
        return len(self.turns)

    def count(self, role: str) -> int:
        return sum(1 for r, _ in self.turns if r == role)


# ── Walker + parser ────────────────────────────────────────────────────


def discover_sessions(
    claude_projects_root: Path = DEFAULT_CC_PROJECTS_ROOT,
) -> Iterator[Path]:
    """Yield every ``*.jsonl`` session file under the Claude Code
    projects root. Stable ordering for reproducible manifests."""
    if not claude_projects_root.exists():
        return
    for project_dir in sorted(claude_projects_root.iterdir()):
        if not project_dir.is_dir():
            continue
        for jsonl in sorted(project_dir.glob("*.jsonl")):
            yield jsonl


def _extract_text_from_message(msg: dict | str) -> str:
    """Pull plain text from a CC message payload.

    User messages have ``message.content`` as a string. Assistant
    messages have it as a list of typed blocks; we keep ``text`` blocks
    and drop ``thinking`` / ``tool_use`` / ``tool_result`` (those are
    operational noise in the historical-seed context).
    """
    if isinstance(msg, str):
        return msg.strip()
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content", "")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text = block.get("text", "")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
    return "\n\n".join(parts)


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def parse_session(jsonl_path: Path) -> ClaudeCodeSession | None:
    """Parse a JSONL into a session. Returns None if no user/assistant
    events were found (some files contain only metadata events)."""
    uuid = jsonl_path.stem
    cwd = ""
    git_branch = ""
    started_at: datetime | None = None
    ended_at: datetime | None = None
    turns: list[tuple[str, str]] = []

    with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            ev_type = ev.get("type", "")

            if not cwd:
                ev_cwd = ev.get("cwd")
                if isinstance(ev_cwd, str) and ev_cwd:
                    cwd = ev_cwd
            if not git_branch:
                ev_branch = ev.get("gitBranch")
                if isinstance(ev_branch, str) and ev_branch:
                    git_branch = ev_branch

            ts = _parse_ts(ev.get("timestamp"))
            if ts and (started_at is None or ts < started_at):
                started_at = ts
            if ts and (ended_at is None or ts > ended_at):
                ended_at = ts

            if ev_type in ("user", "assistant"):
                text = _extract_text_from_message(ev.get("message", {}))
                if text:
                    turns.append((ev_type, text))

    if not turns:
        return None

    return ClaudeCodeSession(
        uuid=uuid,
        project=normalize_project(cwd),
        cwd=cwd,
        git_branch=git_branch,
        started_at=started_at,
        ended_at=ended_at,
        turns=turns,
        file_path=jsonl_path,
    )


# ── Manifest ───────────────────────────────────────────────────────────


def _load_manifest(cfg: Config) -> ImportManifest:
    return ImportManifest.load(
        cfg.weave_dir / MANIFEST_DIR, MANIFEST_NAME, id_field=MANIFEST_ID_FIELD
    )


# ── Materialisation ────────────────────────────────────────────────────


def _build_session_body(session: ClaudeCodeSession) -> str:
    """Render the session note's markdown body.

    The transcript is preserved verbatim (interleaved user/assistant
    turns). The synthesis pass downstream reads this body to compose the
    summary + insight/decision notes, then archives it to a
    ``transcript.md`` companion; we don't pre-summarise here.
    """
    lines: list[str] = []
    lines.append("## Source")
    lines.append("")
    lines.append(f"Imported from Claude Code session `{session.uuid}`.")
    if session.cwd:
        lines.append(f"Original cwd: `{session.cwd}`")
    if session.git_branch:
        lines.append(f"Git branch at session start: `{session.git_branch}`")
    lines.append("")
    lines.append("## Transcript")
    lines.append("")
    # Rendered straight from the recorded order, so back-to-back same-role
    # turns stay in conversational order and a reply can never pair with the
    # wrong request. Per-role turn numbers preserve the old alternating-case
    # byte shape (User 1, Assistant 1, User 2, …).
    numbered: dict[str, int] = {}
    for role, text in session.turns:
        numbered[role] = numbered.get(role, 0) + 1
        lines.append(f"### {role.capitalize()} (turn {numbered[role]})")
        lines.append("")
        lines.append(text)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def materialize_session(
    cfg: Config,
    vm: VaultManager,
    session: ClaudeCodeSession,
    *,
    manifest: ImportManifest | dict,
    dry_run: bool = False,
) -> str | None:
    """Write one session note. Returns vault note id, or None if skipped
    (already in manifest, or dry_run).

    ``manifest`` is normally the shared :class:`ImportManifest`; a plain dict
    with an ``imported_uuids`` map is still accepted for existing callers.
    """
    if isinstance(manifest, ImportManifest):
        imported = manifest.ids
    else:
        imported = manifest.setdefault(MANIFEST_ID_FIELD, {})
    if session.uuid in imported:
        return None
    if dry_run:
        return None

    title_ts = (session.started_at or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M")
    title = f"Claude Code session {title_ts} ({session.project})"

    extra_fm: dict = {
        "imported_from": "claude-code",
        "claude_session_uuid": session.uuid,
        "original_jsonl": str(session.file_path) if session.file_path else "",
        "user_turn_count": session.count("user"),
        "assistant_turn_count": session.count("assistant"),
    }
    if session.cwd:
        extra_fm["source_cwd"] = session.cwd
    if session.git_branch:
        extra_fm["git_branch"] = session.git_branch
    if session.started_at:
        extra_fm["started_at"] = session.started_at.isoformat()
    if session.ended_at:
        extra_fm["ended_at"] = session.ended_at.isoformat()

    body = _build_session_body(session)

    path = vm.create_note(
        note_type=NoteType.SESSION,
        title=title,
        body=body,
        project=session.project,
        tags=["imported", "claude-code"],
        extra_frontmatter=extra_fm,
    )

    note_id = extra_fm.get("id")
    if not note_id:
        from thinkweave.core.vault import parse_frontmatter

        fm, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
        note_id = fm.get("id", "")

    imported[session.uuid] = {
        "note_id": note_id,
        "project": session.project,
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    return note_id


# ── Top-level entry ────────────────────────────────────────────────────


def import_claude_code(
    cfg: Config | None = None,
    *,
    project_filter: str = "",
    dry_run: bool = False,
    sessions_root: Path | None = None,
    since: str = "",
    limit: int = 0,
) -> dict:
    """Walk Claude Code session histories and materialise them as vault
    session notes.

    Args:
        cfg: Vault config; loaded from defaults if None.
        project_filter: If non-empty, only import sessions whose
            *normalized* project matches this name.
        dry_run: If True, returns per-project counts without writing.
        sessions_root: Override for the CC projects root
            (default ``~/.claude/projects``). Named uniformly with the other
            harnesses' importers so ``weave import`` can drive any of them
            through one profile-declared entry point.
        since: ISO date (``YYYY-MM-DD``). Sessions whose ``started_at``
            is older are tallied as ``skipped_since`` and not imported.
            Empty string disables the filter.
        limit: Cap on materialised session count (0 = unbounded). When
            set, sessions are processed **newest-first** so the cap
            keeps the most recent work — the natural shape for
            ``--sample-only`` previews from the onboard flow.

    Returns:
        Stats dict: ``{
            "discovered": N, "skipped_no_content": N, "skipped_filter": N,
            "skipped_already_imported": N, "skipped_since": N,
            "materialized": N, "per_project": {...}, "errors": [...],
        }``
    """
    cfg = cfg or load_config()
    root = sessions_root or DEFAULT_CC_PROJECTS_ROOT

    stats: dict = {
        "discovered": 0,
        "skipped_no_content": 0,
        "skipped_filter": 0,
        "skipped_already_imported": 0,
        "skipped_since": 0,
        "materialized": 0,
        "per_project": {},
        "errors": [],
    }

    if not root.exists():
        stats["errors"].append(f"Claude Code projects root not found: {root}")
        return stats

    since_dt: datetime | None = None
    if since:
        try:
            since_dt = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            stats["errors"].append(f"--since must be YYYY-MM-DD, got {since!r}")
            return stats

    vm = VaultManager(config=cfg) if not dry_run else None
    if vm:
        vm.ensure_dirs()

    manifest = _load_manifest(cfg)

    # When `limit` is set, parse every session up-front, sort newest-first,
    # then materialise the head. Without `limit` we keep the streaming path
    # (manifest order, lower memory) — the cost of a full pre-pass on small
    # imports is negligible but unnecessary.
    if limit > 0:
        parsed: list[ClaudeCodeSession] = []
        for jsonl in discover_sessions(root):
            stats["discovered"] += 1
            try:
                session = parse_session(jsonl)
            except Exception as e:
                stats["errors"].append(f"{jsonl}: {type(e).__name__}: {e}")
                continue
            if session is None:
                stats["skipped_no_content"] += 1
                continue
            parsed.append(session)
        parsed.sort(key=lambda s: s.started_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        sessions_iter: Iterator[ClaudeCodeSession] = iter(parsed)
    else:
        def _stream() -> Iterator[ClaudeCodeSession]:
            for jsonl in discover_sessions(root):
                stats["discovered"] += 1
                try:
                    session = parse_session(jsonl)
                except Exception as e:
                    stats["errors"].append(f"{jsonl}: {type(e).__name__}: {e}")
                    continue
                if session is None:
                    stats["skipped_no_content"] += 1
                    continue
                yield session
        sessions_iter = _stream()

    for session in sessions_iter:
        if project_filter and session.project != project_filter:
            stats["skipped_filter"] += 1
            continue

        if since_dt is not None:
            if session.started_at is None or session.started_at < since_dt:
                stats["skipped_since"] += 1
                continue

        if manifest.is_imported(session.uuid):
            stats["skipped_already_imported"] += 1
            continue

        per_proj = stats["per_project"].setdefault(
            session.project, {"materialized": 0, "discovered": 0}
        )
        per_proj["discovered"] += 1

        if dry_run:
            per_proj["materialized"] += 1
            stats["materialized"] += 1
            if limit and stats["materialized"] >= limit:
                break
            continue

        try:
            note_id = materialize_session(
                cfg, vm, session, manifest=manifest, dry_run=False
            )
            if note_id:
                per_proj["materialized"] += 1
                stats["materialized"] += 1
        except Exception as e:
            src = session.file_path or session.uuid
            stats["errors"].append(f"{src}: {type(e).__name__}: {e}")

        if limit and stats["materialized"] >= limit:
            break

    if not dry_run:
        manifest.save()

    return stats
