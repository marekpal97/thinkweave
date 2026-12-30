"""Deterministic extraction from session events — no LLM required.

Produces structured metadata from JSONL event buffers:
- Summary from files, commits, tests
- Decision skeletons from multi-file commits
- Concept assignment from file paths using ontology patterns
- Failure tagging from insight content keywords
- Prompt primitive (E2): typed user-prompt events lifted from the buffer,
  with a conservative probe classifier
- Auto-todo extraction (E5): lift "TODO: X" / "we should X" / "next step: X"
  patterns out of session text into ``Todo`` entries
"""

from __future__ import annotations

from collections import Counter

import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


@dataclass
class DecisionSkeleton:
    """A candidate decision extracted from commit data."""
    title: str
    file_paths: list[str]
    commit_hash: str = ""
    concepts: list[str] = field(default_factory=list)


@dataclass
class FailureSignal:
    """A failure detected from insight content."""
    title: str
    body: str
    source: str = "insight"  # "insight" or "test"


@dataclass
class ExtractResult:
    """Result of deterministic extraction."""
    summary: str
    files_touched: list[str]
    commits: list[dict]
    test_runs: list[dict]
    insights: list[str]
    git_branch: str
    decision_skeletons: list[DecisionSkeleton]
    failure_signals: list[FailureSignal]
    concepts: list[str]  # concepts inferred from file paths
    pull_requests: list[dict] = field(default_factory=list)  # mutating `gh pr` calls
    # What the rail fired, by row tag: ``Skill`` rows (a skill invoked by
    # tool or declared on a prompt) and ``nudge`` rows.
    tools: dict[str, int] = field(default_factory=dict)


# Patterns mapping file path components to concepts
_PATH_CONCEPT_PATTERNS: list[tuple[str, str]] = [
    (r"test[_s]?", "pytest"),
    (r"\.py$", "python"),
    (r"\.ts$|\.tsx$", "typescript"),
    (r"\.rs$", "rust"),
    (r"\.go$", "go"),
    (r"docker|Dockerfile", "docker"),
    (r"sql|\.db$|sqlite", "sqlite"),
    (r"mcp", "mcp"),
    (r"hook", "claude-code"),
    (r"obsidian|vault", "obsidian"),
    (r"embed", "embeddings"),
    (r"index|fts|search", "fts5"),
    (r"graph|edge", "knowledge-graph"),
    (r"pipeline", "pipeline"),
    (r"fastapi|api", "api"),
    (r"pydantic|model", "pydantic"),
]

# Keywords in insight text that signal failures
_FAILURE_KEYWORDS = re.compile(
    r"\b(fail(?:ed|ure|s)?|broke|broken|revert(?:ed)?|abandoned|didn't work|wrong approach|"
    r"backed out|rolled back|gave up|dead end|mistake)\b",
    re.IGNORECASE,
)


def extract_deterministic(
    events: list[dict],
    ontology: dict[str, list[str]] | None = None,
) -> ExtractResult:
    """Extract structured metadata from session events without LLM.

    Args:
        events: List of event dicts from JSONL buffer.
        ontology: Optional domain→[concepts] dict for enriched concept assignment.

    Returns:
        ExtractResult with summary, decision skeletons, failure signals, etc.
    """
    # Summarize events (same logic as handler._summarize_events)
    files: list[str] = []
    commits: list[dict] = []
    test_runs: list[dict] = []
    insights: list[str] = []
    git_branch = ""
    pull_requests: list[dict] = []
    tools: Counter = Counter()

    for ev in events:
        if ev.get("tool") == "Skill":
            tools["Skill"] += 1
        if ev.get("type") == "nudge":
            tools["nudge"] += 1
        if "file" in ev:
            files.append(ev["file"])
        if "commit" in ev:
            commits.append(ev["commit"])
        if "test_run" in ev:
            test_runs.append(ev["test_run"])
        if "insights" in ev:
            insights.extend(ev["insights"])
        if "git_branch" in ev:
            git_branch = ev["git_branch"]
        if "pull_request" in ev:
            pull_requests.append(ev["pull_request"])

    # Deduplicate files preserving order
    seen: set[str] = set()
    deduped: list[str] = []
    for f in files:
        if f not in seen:
            seen.add(f)
            deduped.append(f)

    # Build summary
    summary = _build_summary(deduped, commits, test_runs, len(events))

    # Generate decision skeletons from commits with 3+ files
    skeletons = _extract_decision_skeletons(commits)

    # Detect failure signals from insights
    failures = _detect_failure_signals(insights, test_runs)

    # Assign concepts from file paths
    all_paths = deduped[:]
    for c in commits:
        if isinstance(c, dict):
            all_paths.extend(c.get("files", []))
    concepts = assign_concepts_from_paths(all_paths, ontology)

    # Also assign concepts to decision skeletons
    for skeleton in skeletons:
        skeleton.concepts = assign_concepts_from_paths(skeleton.file_paths, ontology)

    return ExtractResult(
        summary=summary,
        files_touched=deduped,
        commits=commits,
        test_runs=test_runs,
        insights=insights,
        git_branch=git_branch,
        decision_skeletons=skeletons,
        failure_signals=failures,
        concepts=concepts,
        pull_requests=pull_requests,
        tools=dict(tools),
    )


#: The no-metadata auto-summary: what a session's summary says when it has no
#: files, commits or test runs. Its producer formats this and the SessionStart
#: payload builder filters on it, so the shape is declared once instead of
#: being a string each site re-types.
TOOL_EVENTS_FALLBACK = "tool events recorded"


def is_tool_events_fallback(summary: str) -> bool:
    """True when a session summary says nothing but "N tool events recorded"."""
    count, marker, rest = summary.strip().rstrip(".").partition(TOOL_EVENTS_FALLBACK)
    return bool(marker) and not rest.strip() and count.strip().isdigit()


def _build_summary(
    files_touched: list[str],
    commits: list[dict],
    test_runs: list[dict],
    event_count: int,
) -> str:
    """Build a metadata-based auto-summary."""
    parts: list[str] = []
    if files_touched:
        basenames = [Path(f).name for f in files_touched[:5]]
        more = f" (+{len(files_touched) - 5} more)" if len(files_touched) > 5 else ""
        parts.append(f"Edited {len(files_touched)} files: {', '.join(basenames)}{more}")
    if commits:
        msgs = []
        for c in commits[:3]:
            if isinstance(c, dict):
                msgs.append(c.get("message", "")[:60])
            else:
                msgs.append(str(c)[:60])
        parts.append(f"Commits: {'; '.join(msgs)}")
    if test_runs:
        for tr in test_runs[:2]:
            if isinstance(tr, dict):
                p = tr.get("passed", 0)
                f = tr.get("failed", 0)
                parts.append(f"Tests: {p} passed, {f} failed")
    if not parts:
        parts.append(f"{event_count} {TOOL_EVENTS_FALLBACK}")
    return ". ".join(parts) + "."


def _extract_decision_skeletons(commits: list[dict]) -> list[DecisionSkeleton]:
    """Generate decision skeletons from commits that touch 3+ files."""
    skeletons = []
    for commit in commits:
        if not isinstance(commit, dict):
            continue
        commit_files = commit.get("files", [])
        if len(commit_files) >= 3:
            message = commit.get("message", "Untitled commit")
            skeletons.append(DecisionSkeleton(
                title=message,
                file_paths=commit_files,
                commit_hash=commit.get("hash", ""),
            ))
    return skeletons


def _detect_failure_signals(
    insights: list[str], test_runs: list[dict]
) -> list[FailureSignal]:
    """Detect failure signals from insight content and test results."""
    failures = []

    for insight in insights:
        if _FAILURE_KEYWORDS.search(insight):
            # Extract first meaningful line as title
            lines = [l.strip() for l in insight.split("\n") if l.strip()]
            title = lines[0][:80] if lines else "Failure detected"
            failures.append(FailureSignal(
                title=title,
                body=insight,
                source="insight",
            ))

    for tr in test_runs:
        if isinstance(tr, dict) and tr.get("failed", 0) > 0:
            cmd = tr.get("command", "pytest")[:80]
            failures.append(FailureSignal(
                title=f"Test failures: {tr['failed']} failed",
                body=f"Command: {cmd}\nPassed: {tr.get('passed', 0)}, Failed: {tr['failed']}",
                source="test",
            ))

    return failures


# ---------------------------------------------------------------------------
# Prompt primitive (Phase 4 E)
# ---------------------------------------------------------------------------


@dataclass
class Prompt:
    """A captured user prompt event lifted from the JSONL buffer.

    The shape mirrors what ``surfaces/hooks/handler._handle_user_prompt_submit``
    writes (one JSONL line per submission). ``ts`` is the wall-clock UTC
    moment of capture; ``session_id`` is the Claude Code session UUID
    (``hook_input["session_id"]``), not a vault note id.
    """

    ts: datetime
    text: str
    session_id: str
    project: str | None = None
    cwd: str | None = None
    classification: str | None = None
    origin: str | None = None
    """Where a wrap took the prompt from; None when a hook captured it."""


# Blocks the harness delivers through the prompt channel without the user
# typing them, such as Claude Code's background-task completion notices.
_INJECTED = re.compile(r"\s*(<(task-notification|system-reminder)>.*?</\2>\s*)+", re.S)


def harness_injected(text: str) -> bool:
    """Whether the prompt is only harness-injected blocks, which no reader of
    "what the user asked" should see as the user's words."""
    return bool(_INJECTED.fullmatch(text))


def hook_prompt(event: dict) -> bool:
    """Whether a hook wrote this prompt event. A wrap marks the prompts it adds
    to a session without hooks with their ``origin``."""
    return event.get("type") == "prompt" and not event.get("origin")


def parse_ts(raw: str) -> datetime:
    """Tolerant ISO timestamp parser for prompt events.

    Handler emits ``datetime.now(timezone.utc).isoformat()`` which yields
    a ``+00:00`` suffix Python parses cleanly. Older buffers used a ``Z``
    suffix; we strip it. On any failure we fall back to ``datetime.min``
    so callers can keep going on corrupt rows.
    """
    if not raw:
        return datetime.min
    cleaned = raw.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(cleaned)
    except (ValueError, TypeError):
        return datetime.min


# Multi-registration mitigation (#161): when the same hook script is
# registered on more than one surface (global settings.json, project-local
# settings, plugin hooks.json), every event fires N handler processes and
# the buffer receives N near-identical rows milliseconds apart. Until
# registration single-ownership lands, the enumeration seams collapse those
# echoes at read time: same identity with timestamps inside this window is
# one row. A genuine resubmission of identical text arrives seconds-to-
# minutes later and survives.
_MULTI_REGISTRATION_WINDOW_S = 2.0


def _collapse_echoes(items: list, identity, ts) -> list:
    """Drop items whose ``identity`` matches an earlier-kept item with a
    timestamp inside :data:`_MULTI_REGISTRATION_WINDOW_S`. Unparseable
    timestamps (``datetime.min``) never collapse — better a duplicate than
    a silently dropped real event."""
    kept: list = []
    last_kept_ts: dict = {}
    for item in items:
        key = identity(item)
        t = ts(item)
        prev = last_kept_ts.get(key)
        if (
            prev is not None
            and t != datetime.min
            and prev != datetime.min
            and abs((t - prev).total_seconds()) <= _MULTI_REGISTRATION_WINDOW_S
        ):
            continue
        kept.append(item)
        last_kept_ts[key] = t
    return kept


def extract_prompts(events_jsonl: Path) -> list[Prompt]:
    """Read an events JSONL file and return its ``Prompt`` entries.

    Filters by ``type == "prompt"``. Skips malformed lines (we never
    abort an extraction over a single bad row — the buffer is append-only
    and can be killed mid-write). Returns an empty list when the file
    doesn't exist. Multi-registration echoes (same session + text within
    :data:`_MULTI_REGISTRATION_WINDOW_S`) collapse to one prompt.

    Each returned ``Prompt`` carries a populated ``classification``
    field: ``"probe"`` when a persisted ``probe`` verdict event (written
    by the wrap LLM via ``weave wrap-finalize --verdicts``, #101) shares
    the prompt's timestamp, ``None`` otherwise. The pre-#101 hook-era
    heuristic (``classify_probe``: ``?``-shape + tool lookahead) is gone —
    the labeler is the model, the JSONL rows are the record.
    """
    if not events_jsonl.exists():
        return []

    # Probe verdicts join on (ts, prompt_ref-prefix). ts alone would be
    # enough for real capture (one submission, one timestamp) but the ref
    # guard keeps two prompts sharing a timestamp from cross-labeling.
    probe_marks: list[tuple[datetime, str]] = []
    out: list[Prompt] = []
    for row in iter_jsonl(events_jsonl):
        if row.get("type") == "probe":
            t = parse_ts(row.get("ts", ""))
            if t != datetime.min:
                probe_marks.append((t, str(row.get("prompt_ref", ""))))
            continue
        if row.get("type") != "prompt":
            continue
        text = row.get("text", "")
        session_id = row.get("session_id", "")
        if not text or not session_id:
            continue
        out.append(
            Prompt(
                ts=parse_ts(row.get("ts", "")),
                text=str(text),
                session_id=str(session_id),
                project=row.get("project"),
                cwd=row.get("cwd"),
                origin=row.get("origin"),
            )
        )

    out = _collapse_echoes(
        out,
        # A hook can fire twice for one prompt. A wrap writes each one once.
        identity=lambda p: (p.session_id, p.text, p.ts if p.origin else None),
        ts=lambda p: p.ts,
    )

    for prompt in out:
        for t, ref in probe_marks:
            if prompt.ts == t and (not ref or prompt.text.startswith(ref)):
                prompt.classification = "probe"
                break

    return out


# Minimum concept-slug length for probe→concept attribution. Defends
# against the single/2-char garbage pool (2026-06-07 str-iter bug class:
# entries like ``-``, ``[``, individual letters survived as
# ``proposed_concepts``) — those slugs substring-match every probe and
# drown real signal. Two-char concepts (``ai``, ``hf``) are real but the
# false-positive cost dominates; canonicalise them with longer aliases.
_PROBE_CONCEPT_MIN_LEN = 3


# Word-token splitter for probe→concept attribution. Matching whole
# tokens (not raw substrings) is what stops a short slug from firing
# inside an unrelated word.
_WORD_TOKEN_RE = re.compile(r"[a-z0-9]+")


def match_probe_concepts(text: str, vocabulary: Iterable[str]) -> set[str]:
    """Concept attribution for a prompt text: whole-word-token match of
    concept slugs against the text.

    THE shared rule between the live probe-pressure path
    (``operations.prompts.recent_probe_details``) and the SQL projection
    (``Indexer._project_session_prompts`` → ``prompt_concepts``) — keep
    both on this function so the table never disagrees with what the
    pressure aggregate would compute.

    Matching is on word-token boundaries, NOT raw substring: a slug must
    appear either as a standalone token (single-token concepts) or as a
    contiguous run of tokens (hyphenated multi-token concepts like
    ``write-ahead-log`` / ``agent-harness``, matched across either a
    hyphen or whitespace in the text). This is the 2026-06-17 fix for the
    substring-collision class where short slugs (``aml``, ``clo``, ``dag``,
    ``sse``) matched inside unrelated words (``yaml``, ``close``) and
    drowned real signal. The 3-char minimum (below) still guards the
    single/2-char garbage pool.
    """
    text_lower = (text or "").strip().lower()
    if not text_lower:
        return set()
    tokens = _WORD_TOKEN_RE.findall(text_lower)
    if not tokens:
        return set()
    unigrams = set(tokens)
    # " a b c " form lets a multi-token concept phrase be found as a
    # contiguous token run via one substring check.
    joined = " " + " ".join(tokens) + " "
    out: set[str] = set()
    for concept in vocabulary:
        if not concept or len(concept) < _PROBE_CONCEPT_MIN_LEN:
            continue
        c_tokens = _WORD_TOKEN_RE.findall(concept.lower())
        if not c_tokens:
            continue
        if len(c_tokens) == 1:
            if c_tokens[0] in unigrams:
                out.add(concept)
        elif (" " + " ".join(c_tokens) + " ") in joined:
            out.add(concept)
    return out


# ---------------------------------------------------------------------------
# Feedback register (issues #70 → #101) — the human reward channel
# ---------------------------------------------------------------------------
#
# ``feedback`` events label user prompts as ``correction`` or
# ``confirmation`` — the reward signal for the self-improvement flywheel:
# which of our actions the user pushed back on, and which they endorsed.
# Since #101 the labeler is an LLM pass, not a hook-time lexicon: the /wrap
# LLM (which holds the conversation) composes verdicts and hands them to
# ``weave wrap-finalize --feedback``, whose deterministic step appends the
# events (see ``operations.wrap``). Catch-up for unwrapped sessions rides
# /dream's wrap-worker on the same rail. The event schema is frozen — it
# predates #101 and downstream consumers (export, projections) key on it.


def iter_jsonl(path: Path) -> Iterator[dict]:
    """Tolerantly iterate the dict rows of an append-only JSONL file.

    Skips blank and malformed lines; yields nothing for an absent file.
    """
    if not path.exists():
        return
    # Not splitlines(): a text can hold a line separator that JSON leaves as is.
    for line in path.read_text(encoding="utf-8").split("\n"):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            yield row


def feedback_events(events_jsonl: Path) -> list[dict]:
    """Enumerate ``type == "feedback"`` events from a session's events JSONL.

    The enumeration seam for wrap/export consumers of the feedback register.
    Reads either the archived ``events.jsonl`` (post-Stop) or a live buffer
    file — both share the append-only JSONL shape — and returns the feedback
    event dicts (``register``, ``ts``, ``session_id``, ``prompt_ref``) in
    file order. Skips malformed rows; returns ``[]`` when the file is absent
    or carries no feedback rows. Multi-registration echoes from the
    pre-#101 hook-time labeler collapse to one row (#161). No attribution
    is resolved here: consumers fuzzy-join on timestamp adjacency within
    the session (post-#101 rows reuse the prompt event's exact ``ts``).
    """
    out = [r for r in iter_jsonl(events_jsonl) if r.get("type") == "feedback"]
    return _collapse_echoes(
        out,
        identity=lambda r: (
            r.get("session_id", ""),
            r.get("register", ""),
            r.get("prompt_ref", ""),
        ),
        ts=lambda r: parse_ts(r.get("ts", "")),
    )


# ---------------------------------------------------------------------------
# Auto-todo extraction (Phase 4 E5)
# ---------------------------------------------------------------------------


@dataclass
class Todo:
    """A candidate TODO lifted from session text."""

    text: str
    source_session_id: str = ""
    source_event_idx: int = -1


# Match an explicit TODO/FIXME/next-step/follow-up marker and capture the
# action text after it. High-precision by design:
#   - The marker needs a real ``:`` separator followed by whitespace, so a
#     compound word like "todo-tag" no longer fires (the bare hyphen in
#     ``[:\-]`` used to let "todo-tag queue" through as a false positive).
#   - ``\b`` after the keyword prevents "todos"/"fixmexyz" mid-word matches.
# The old soft ``we should / i should`` pattern was removed: it fired on any
# rhetorical "we should …" in narrative prose, which is almost all noise.
_TODO_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bTODO\b\s*:\s+(.+)", re.IGNORECASE),
    re.compile(r"\bFIXME\b\s*:\s+(.+)", re.IGNORECASE),
    re.compile(r"\bnext\s+step\b\s*:\s+(.+)", re.IGNORECASE),
    re.compile(r"\bfollow[\- ]?up\b\s*:\s+(.+)", re.IGNORECASE),
)


def extract_todos(
    session_text: str,
    source_session_id: str = "",
) -> list[Todo]:
    """Heuristic TODO extraction over raw session narrative.

    Scans line-by-line for explicit ``TODO: …`` / ``FIXME: …`` /
    ``next step: …`` / ``follow-up: …`` markers (each needs a real ``:``
    separator + whitespace, so compound words like "todo-tag" don't fire).
    Returns one ``Todo`` per matching line; the captured text is trimmed
    and clamped to 200 chars.

    Intended for the raw session body only — NOT for curated insight bodies
    or decision rationales (callers must not pass those; the deliberate-todo
    channel for curated notes is the explicit ``todo`` tag). Conservative by
    design — auto-todos go to the user's backlog with an ``[auto]`` marker,
    so a noisy false positive only costs a deletion, not lost knowledge.
    Still: prefer high precision so the marker stays trustworthy.
    """
    if not session_text:
        return []

    seen: set[str] = set()
    out: list[Todo] = []
    for idx, line in enumerate(session_text.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        for pat in _TODO_PATTERNS:
            m = pat.search(stripped)
            if not m:
                continue
            todo_text = m.group(1).strip(" .,;-—:")
            if not todo_text or len(todo_text) < 3:
                break
            todo_text = todo_text[:200]
            key = todo_text.lower()
            if key in seen:
                break
            seen.add(key)
            out.append(
                Todo(
                    text=todo_text,
                    source_session_id=source_session_id,
                    source_event_idx=idx,
                )
            )
            break
    return out


def assign_concepts_from_paths(
    file_paths: list[str],
    ontology: dict[str, list[str]] | None = None,
) -> list[str]:
    """Infer concepts from file paths using regex patterns and ontology.

    Returns deduplicated list of concepts.
    """
    concepts: set[str] = set()
    combined = " ".join(file_paths).lower()

    for pattern, concept in _PATH_CONCEPT_PATTERNS:
        if re.search(pattern, combined):
            concepts.add(concept)

    # If ontology provided, also match concept names against path components
    if ontology:
        path_parts = set()
        for fp in file_paths:
            for part in Path(fp).parts:
                path_parts.add(part.lower().replace("_", "-").replace(".", "-"))
            path_parts.add(Path(fp).stem.lower().replace("_", "-"))

        for _domain, domain_concepts in ontology.items():
            for concept in domain_concepts:
                if concept in path_parts:
                    concepts.add(concept)

    return sorted(concepts)
