"""End-of-session wrap finalization — the deterministic tail of ``/wrap``.

``/wrap`` has two phases. The first is an LLM phase: distil a session
digest from the conversation, then write the session's insights and decisions
via ``weave_extract``. The second is *this* — purely deterministic plumbing:
prune stub session folders, (re)index, judge the freshly written decisions
against git evidence, and refresh the DECISIONS / BACKLOG landing docs, plus a
read-only concept-drift advisory.

Bundling that chain into one in-process call is the whole point: it used to be
~5 separate MCP round-trips, each costing a full model turn on whatever model
the wrap session was running. Here it's one ``weave wrap-finalize`` Bash call
with **zero** model turns.

Pure orchestration over existing operations — returns a structured result; the
CLI surface (``surfaces/cli/wrap.py``) formats the human-readable report.
Imports ``core/`` / ``operations/`` / ``synthesis/`` only — never ``surfaces/``.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from thinkweave.core.config import Config
from thinkweave.core.vault_git import VaultGitError, is_git_vault
from thinkweave.operations.vault_sync import describe, sync_vault


@dataclass
class WrapFinalizeResult:
    """Structured outcome of :func:`finalize_wrap`."""

    session_id: str
    project: str = ""
    orphans_pruned: int = 0
    orphans_freed_bytes: int = 0
    indexed: int = 0
    removed: int = 0
    edges: int = 0
    decisions_judged: int = 0
    verdicts: dict[str, int] = field(default_factory=dict)  # verdict -> count
    landing_written: list[str] = field(default_factory=list)
    drift_text: str = ""
    verdicts_written: int = 0
    verdicts_skipped: int = 0
    verdicts_unmatched: int = 0
    prompts_reprojected: int = 0
    # Prompts this wrap added to a session that no hook recorded, by origin.
    prompts_recorded: dict[str, int] = field(default_factory=dict)
    # Compaction-segment chain (#180): the harness session UUIDs this wrap
    # spanned, chronological. Empty for single-segment sessions.
    segments: list[str] = field(default_factory=list)
    # The task pass (#189): TaskPassResult.as_dict(), empty when no
    # declaration file was passed.
    tasks: dict = field(default_factory=dict)
    # Silent-failure rail (2026-10-10): did the session carry real work
    # evidence (commits / files_touched), and how many notes/decisions
    # actually landed for it. ``work_evidence and not derived_landed`` on a
    # processed session is the signature of a /wrap that skipped extraction.
    work_evidence: bool = False
    derived_landed: int = 0
    # The ex-post judge: verdict rows it wrote over the session's ledger.
    ex_post_rows: int = 0
    errors: list[str] = field(default_factory=list)
    # Sources saved during a session of ``weave start``; they sit outside its folder.
    saved_sources: list[str] = field(default_factory=list)
    # What the last step did with a vault in git; "" for any other vault.
    sync: str = ""
    # Benign anomalies worth surfacing without flipping the exit code
    # (e.g. two verdicts resolving to one prompt).
    warnings: list[str] = field(default_factory=list)
    # Per-step wall time (seconds) — keys: verdicts, prune, index, judge,
    # landing, drift. Populated even when a step errors, so a slow failure
    # is visible.
    timings: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict:
        data = {
            "session_id": self.session_id,
            "project": self.project,
            "orphans_pruned": self.orphans_pruned,
            "orphans_freed_bytes": self.orphans_freed_bytes,
            "indexed": self.indexed,
            "removed": self.removed,
            "edges": self.edges,
            "decisions_judged": self.decisions_judged,
            "verdicts": self.verdicts,
            "landing_written": self.landing_written,
            "drift_text": self.drift_text,
            "verdicts_written": self.verdicts_written,
            "verdicts_skipped": self.verdicts_skipped,
            "verdicts_unmatched": self.verdicts_unmatched,
            "segments": self.segments,
            "tasks": self.tasks,
            "work_evidence": self.work_evidence,
            "derived_landed": self.derived_landed,
            "ex_post_rows": self.ex_post_rows,
            "errors": self.errors,
            "warnings": self.warnings,
            "timings": self.timings,
        }
        for key in ("prompts_recorded", "saved_sources", "sync"):
            if value := getattr(self, key):
                data[key] = value
        return data


def finalize_wrap(
    cfg: Config,
    *,
    session_id: str,
    project: str = "",
    prune: bool = True,
    verdicts: list[dict] | None = None,
    tasks: dict | None = None,
    allow_empty: bool = False,
    prompts: dict | None = None,
) -> WrapFinalizeResult:
    """Run the deterministic post-extraction chain in one process.

    Order:

    0. **prompts** — for a session that no hook recorded, put the user's prompts
       into its ledger (:func:`_record_prompts`). ``prompts`` is what the agent
       supplies: ``{"request": <what a coordinator handed over>, "prompts":
       [<text>, ...]}``.
    0.2. **verdicts** — append the wrap LLM's prompt verdicts (feedback
       registers + probe labels) as events (:func:`_append_verdict_events`).
       Runs first so the events land before any archival/indexing the
       later steps trigger.
    0.5. **tasks** — the wrap task pass
       (:func:`thinkweave.operations.tasks.apply_declaration`) over the
       declaration file the wrap LLM composed. Before the reindex, so the
       task notes it writes land in the same index pass.
    1. **prune** orphan session folders (conservative GC; ``session_id`` is
       protected). Done first so the reindex in step 2 also drops their rows.
    2. **index** — incremental rebuild. Picks up the notes ``weave_extract`` just
       wrote and removes any pruned folders' rows in the same pass.
    2.5. **ex-post** — the ex-post judge over each chain folder's ledger
       (:func:`thinkweave.operations.verdicts.ex_post_pass`). A call that
       gives no verdict is logged as a miss and lands in ``warnings``; it
       never fails the wrap.
    3. **judge** — ``judge_and_writeback(session_id=...)``: verdict + status
       onto each new decision, batched, re-indexing touched files.
    3.5. **citation lint** — decisions this wrap minted whose body cites no
       note id are listed under ``warnings`` (never an error), with the notes
       served to this session spelled out as ready-made ``[[path|id]]`` links
       (:func:`_lint_citations`).
    4. **landing** — regenerate DECISIONS.md + BACKLOG.md (cheap; always done).
       STATE.md is *not* touched — refreshing it is an LLM judgment call the
       wrap skill makes, not this deterministic tail.
    5. **drift** — read-only concept-drift advisory; surfaced in the result,
       never acted on here.
    6. **silent-failure rail** — a session that changed files but landed zero
       derived notes is a broken ``/wrap`` (the extraction no-op'd). Records an
       error (exit 1) unless ``allow_empty`` downgrades it to a warning. A
       session that changed files but declared no task is warned.
    7. **sync** — a vault in git is committed and synced. A sync that fails is a
       warning: what it committed goes out with the next one.

    Every step is wrapped: a failure in one is recorded in ``errors`` and the
    rest still run. Returns a :class:`WrapFinalizeResult`.
    """
    result = WrapFinalizeResult(session_id=session_id, project=project)

    # Resolve the segment chain ONCE — the verdict join, segments record,
    # prune shield and reprojection all consume the same resolution (it
    # re-reads every candidate's events per call, so 4 calls was 4 scans).
    try:
        chain = _resolve_session_chain(cfg, session_id, project)
    except Exception as e:  # noqa: BLE001
        chain = []
        result.errors.append(f"resolve: {e}")

    # 0. prompts of a session without hooks --------------------------------
    try:
        _record_prompts(cfg, session_id, prompts or {}, result, chain)
    except Exception as e:  # noqa: BLE001
        result.errors.append(f"prompts: {e}")

    # 0.2. prompt verdicts → events (#101) ---------------------------------
    if verdicts:
        _t = time.perf_counter()
        try:
            _append_verdict_events(session_id, verdicts, result, chain)
        except Exception as e:  # noqa: BLE001 — best-effort labeler
            result.errors.append(f"verdicts: {e}")
        # ponytail: the segments: record only lands on verdict-bearing
        # wraps — a verdict-less multi-segment wrap leaves no durable
        # chain. Upgrade path: hoist _record_segments out of this
        # branch once a verdict-less consumer (task-trace) needs it.
        try:
            _record_segments(chain, result)
        except Exception as e:  # noqa: BLE001 — bookkeeping must not
            # flip the exit code after successful verdict writes
            result.warnings.append(f"segments: {e}")
        result.timings["verdicts"] = time.perf_counter() - _t

    # 0.5. wrap task pass -------------------------------------------------
    if tasks is not None:
        _t = time.perf_counter()
        try:
            from thinkweave.core.buffer import buffer_path
            from thinkweave.operations.tasks import apply_declaration

            # The chain holds the archived streams. Once a Stop has archived
            # the session, the CURRENT turn's rows (the /wrap Skill row among
            # them) sit in a live buffer alongside the archive, which the
            # chain excludes as post-archive noise (#181). The pass folds
            # that buffer too and drops rows a per-turn Stop already
            # mirrored, so the round counts the turn that wrapped (#364).
            streams = [ev for ev, _d, _fm in chain]
            for live in _live_buffers(cfg, session_id, chain):
                if live not in streams:
                    streams.append(live)
            streams = streams or [buffer_path(cfg.weave_dir, session_id)]
            folders = [d for _ev, d, _fm in chain if d is not None]
            pass_result = apply_declaration(
                cfg,
                tasks,
                session_key=session_id,
                project=project,
                streams=streams,
                folders=folders,
            )
            result.tasks = pass_result.as_dict()
            result.errors.extend(f"tasks: {e}" for e in pass_result.errors)
            result.warnings.extend(f"tasks: {w}" for w in pass_result.warnings)
        except Exception as e:  # noqa: BLE001
            result.errors.append(f"tasks: {e}")
        finally:
            result.timings["tasks"] = time.perf_counter() - _t

    # 1. prune orphan session folders -------------------------------------
    if prune:
        _t = time.perf_counter()
        try:
            from thinkweave.operations.prune import find_orphans, prune_orphans, wrap_may_prune

            # #181/#180: shield every folder the chain resolved to —
            # verdicts were just written there, and their id fields may
            # name a sibling note (force-minted ses- id) or an earlier
            # compaction segment the caller's id doesn't match.
            chain_dirs = {d for _ev, d, _fm in chain if d is not None}
            orphans = [
                o
                for o in find_orphans(
                    cfg, project=project, current_session_id=session_id
                )
                if o not in chain_dirs and wrap_may_prune(cfg, o)
            ]
            if orphans:
                pr = prune_orphans(orphans, dry_run=False)
                result.orphans_pruned = pr.deleted
                result.orphans_freed_bytes = pr.freed_bytes
        except Exception as e:  # noqa: BLE001 — best-effort GC
            result.errors.append(f"prune: {e}")
        finally:
            result.timings["prune"] = time.perf_counter() - _t

    # 2. reindex ----------------------------------------------------------
    _t = time.perf_counter()
    try:
        from thinkweave.core.indexer import Indexer
        from thinkweave.core.vault import VaultManager

        VaultManager(config=cfg).ensure_dirs()
        idx = Indexer(config=cfg)
        try:
            _list_saved_sources(idx, chain, result)
            stats = idx.rebuild(full=False)
        finally:
            idx.close()
        result.indexed = stats.get("indexed", 0)
        result.removed = stats.get("removed", 0)
        result.edges = stats.get("edges", 0)
        # Verdicts landed in events.jsonl, not session.md — the incremental
        # rebuild above won't re-project this session's prompts on its own.
        if verdicts or result.prompts_recorded:
            idx = Indexer(config=cfg)
            try:
                result.prompts_reprojected = sum(
                    idx.reproject_session_prompts(nid)
                    for nid in _chain_note_ids(chain, session_id)
                )
            finally:
                idx.close()
    except Exception as e:  # noqa: BLE001
        result.errors.append(f"index: {e}")
    finally:
        result.timings["index"] = time.perf_counter() - _t

    # 2.5. ex-post judge ---------------------------------------------------
    _t = time.perf_counter()
    try:
        from thinkweave.operations.verdicts import Ledger, ex_post_pass

        for _ev, d, fm in chain:
            if d is None or fm is None:
                continue
            ledger = Ledger.read(cfg, str(fm.get("source_session") or ""), d)
            judged_ex_post = ex_post_pass(cfg, ledger)
            result.ex_post_rows += judged_ex_post.rows
            result.warnings.extend(
                f"ex_post: {m}" for m in judged_ex_post.misses + judged_ex_post.malformed
            )
    except Exception as e:  # noqa: BLE001 — the judge never fails a wrap
        result.warnings.append(f"ex_post: {e}")
    finally:
        result.timings["ex_post"] = time.perf_counter() - _t

    # 3. judge extracted decisions + write back verdict/status ------------
    _t = time.perf_counter()
    judged: list = []
    try:
        from thinkweave.operations.decisions import (
            judge_and_writeback,
            rejudge_supersession_predecessors,
        )

        judged = judge_and_writeback(cfg, session_id=session_id)
        if not judged and session_id.startswith("ses-"):
            # Decisions written before the extract path stamped the note id
            # carry the harness UUID instead. Fall back to that source id so
            # the judge still finds them (the repair migration is separate).
            src = _source_session_of(cfg, session_id)
            if src and src != session_id:
                judged = judge_and_writeback(cfg, session_id=src)
        result.decisions_judged = len(judged)
        for _dec, res in judged:
            verdict = res.get("verdict", "unknown")
            result.verdicts[verdict] = result.verdicts.get(verdict, 0) + 1

        # Evidence-gated supersession flip. weave_extract only *enqueues* a
        # predecessor when a new decision declares ``supersedes: [dec-X]`` —
        # it never flips status. The wrap worker holds this session's commits,
        # so re-judge every such predecessor now: blame survival decides
        # whether the predecessor's lines were actually replaced (→
        # ``superseded``) or still co-contribute (→ ``kept``). Predecessors
        # whose successor isn't committed yet stay put and wait for a later
        # cycle (dream apply drains the headless/deferred backlog).
        pred_ids: list[str] = []
        for _dec, _res in judged:
            sup = _dec.frontmatter.get("supersedes") or []
            if isinstance(sup, str):
                sup = [sup]
            pred_ids.extend(str(s) for s in sup if s)
        if pred_ids:
            pred_judged = rejudge_supersession_predecessors(cfg, pred_ids)
            result.decisions_judged += len(pred_judged)
            for _dec, res in pred_judged:
                verdict = res.get("verdict", "unknown")
                result.verdicts[verdict] = result.verdicts.get(verdict, 0) + 1
    except Exception as e:  # noqa: BLE001
        result.errors.append(f"judge: {e}")
    finally:
        result.timings["judge"] = time.perf_counter() - _t

    # 3.5 citation lint ---------------------------------------------------
    try:
        _lint_citations(cfg, judged, result)
    except Exception as e:  # noqa: BLE001 — a lint never fails a wrap
        result.warnings.append(f"citation lint: {e}")

    # 4. refresh DECISIONS + BACKLOG landing docs -------------------------
    # Two cheap SQL renders, not collapsible: ``write_landing_docs`` has no
    # project-scoped ``all`` value — ``docs="all"`` would wrongly regenerate
    # STATE.md (LLM-owned) and THEMES.md (global). Timings confirm sub-second.
    _t = time.perf_counter()
    if project:
        try:
            from thinkweave.synthesis.landing import write_landing_docs

            for doc in ("decisions", "backlog"):
                written = write_landing_docs(cfg, project, docs=doc)
                result.landing_written.extend(sorted(written.keys()))
        except Exception as e:  # noqa: BLE001
            result.errors.append(f"landing: {e}")
    else:
        result.errors.append("landing: skipped (no project)")
    result.timings["landing"] = time.perf_counter() - _t

    # 5. concept-drift advisory (read-only) -------------------------------
    _t = time.perf_counter()
    try:
        from thinkweave.operations.concepts import drift as concept_drift

        d = concept_drift(cfg, project=project)
        result.drift_text = (d.get("text") or "").strip()
    except Exception as e:  # noqa: BLE001
        result.errors.append(f"drift: {e}")
    finally:
        result.timings["drift"] = time.perf_counter() - _t

    # 6. silent-failure rail (2026-10-10) --------------------------------
    # A passive Stop-hook marks the live session processed BEFORE an explicit
    # /wrap runs. A model that then treats the ``already processed`` no-op as
    # final (instead of re-running weave_extract with force=true) writes
    # NOTHING — and the old tail reindexed 0 notes and exited 0, so the loss
    # was silent. Fire loudly when the session changed files (work_evidence)
    # but zero derived notes landed. Pure Q&A wraps have no work evidence and
    # stay green; ``allow_empty`` downgrades the error for a deliberate
    # nothing-to-capture wrap.
    try:
        processed, work_evidence, landed = _wrap_landing_gap(cfg, session_id, chain)
        result.work_evidence = work_evidence
        result.derived_landed = landed
        if work_evidence and landed == 0:
            gap_msg = (
                "no insights/decisions/todos landed for a session that changed "
                "files (work_evidence=True, derived_landed=0) — /wrap most "
                "likely skipped weave_extract on an 'already processed' no-op "
                "instead of re-running with force=true; this session's "
                "knowledge was NOT captured. Re-run weave_extract with "
                "force=true (pass --allow-empty only if there was genuinely "
                "nothing to record)."
            )
            if allow_empty:
                result.warnings.append(gap_msg)
            else:
                result.errors.append(gap_msg)
        if work_evidence and not (tasks or {}).get("declared"):
            result.warnings.append(
                "the session changed files but declared no task — its work "
                "lands on none; pass --tasks to record where it belongs"
            )
    except Exception as e:  # noqa: BLE001 — a broken rail must not mask the rest
        result.warnings.append(f"landing-gap check: {e}")

    # 7. sync a vault in git ----------------------------------------------
    # Last, so that it takes everything above along.
    if is_git_vault(cfg.vault_root):
        _t = time.perf_counter()
        try:
            _final_sync(cfg, result)
        except Exception as e:  # noqa: BLE001 — the wrap is done; a later sync pushes it
            result.sync = "NOT synced; the next `weave sync` takes this session along"
            result.warnings.append(f"sync: {describe(e) if isinstance(e, VaultGitError) else e}")
        finally:
            result.timings["sync"] = time.perf_counter() - _t

    return result


def _final_sync(cfg: Config, result: WrapFinalizeResult) -> None:
    done, twice = sync_vault(cfg)
    if not done.remote:
        result.sync = f"{done.committed} file(s) committed; the vault has no remote"
    else:
        result.sync = f"{done.committed} file(s) committed, {len(done.pulled)} pulled, level with the remote"
    result.warnings.extend(twice)


def _list_saved_sources(idx, chain: list, result: WrapFinalizeResult) -> None:
    """Write the sources that name this session onto its note."""
    for _stream, folder, fm in chain:
        if folder is None or not (fm or {}).get("id"):
            continue
        rows = idx.db.execute(
            "SELECT id FROM notes WHERE type = 'source' "
            "AND json_extract(frontmatter, '$.source_session') = ? ORDER BY id",
            (fm["id"],),
        ).fetchall()
        if ids := [row["id"] for row in rows]:
            idx.vault.update_note(folder / "session.md", frontmatter_updates={"saved_sources": ids})
            result.saved_sources.extend(ids)


def _resolve_session_chain(
    cfg: Config, session_id: str, project: str
) -> list[tuple[Path, Path | None, dict | None]]:
    """Locate the logical session's event streams without creating anything.

    Returns ``[(events_file, session_folder-or-None, frontmatter-or-None),
    ...]``, best-ranked first: the head is the PRIMARY stream (#181's single-file resolution)
    and the tail is the rest of the compaction-segment chain (#180 — a
    long-running session spans several harness session UUIDs, one per
    context compaction, each buffering its prompts under its own id).

    Membership. Primary candidates match the session's identities — the id
    passed in and, for a ses- id, its ``source_session`` UUID (#181: a
    forced re-extract splits one session across sibling folders). The chain
    then admits sibling folders that share a primary candidate's
    ``logical_session`` (the cross-segment key hooks stamp from the
    transcript's ``bridgeSessionId``) or whose ``source_session`` appears
    in a primary's ``segments:`` list (the durable record a previous wrap
    wrote) — subject to the real-wrap exclusion in
    ``core.vault.is_chain_sibling``, the one membership rule this join and
    the RLVR chain union share (rationale lives on the predicate).

    Ranking (#181, unchanged within a class): id-matched folders outrank
    chain-admitted ones; folders whose events actually contain prompt rows
    outrank promptless siblings; then the most recently written file wins,
    folder name breaking exact mtime ties. A member folder without an
    archived ``events.jsonl`` reads its live buffer keyed by its
    ``source_session`` — a buffer ALONGSIDE an archive stays post-archive
    noise (#181), never a chain member.

    Last resort (no folder yielded a file): the live buffer keyed by
    ``session_id``, then by the source UUID.
    """
    from thinkweave.core.events import extract_prompts

    if not session_id:
        # An empty id must resolve nothing — ids={""} would
        # startswith-match EVERY folder as a primary.
        return []
    ids = {session_id}
    src = _source_session_of(cfg, session_id) if session_id.startswith("ses-") else ""
    if src:
        ids.add(src)
    ranked: list[tuple[tuple, Path, Path]] = []
    if project:
        sessions_dir = cfg.vault_root / "projects" / project / "sessions"
        if sessions_dir.exists():
            from thinkweave.core.vault import is_chain_sibling, read_session_fm

            folders: list[tuple[Path, dict | None]] = []
            for d in sessions_dir.iterdir():
                if not d.is_dir() or d.name == "misc":
                    continue
                folders.append((d, read_session_fm(d / "session.md")))

            def id_matched(d: Path, fm: dict | None) -> bool:
                if any(d.name.startswith(i) for i in ids):
                    return True
                return fm is not None and (
                    fm.get("source_session") in ids or fm.get("id") in ids
                )

            keys: set[str] = set()
            segment_ids: set[str] = set()
            for d, fm in folders:
                if fm is None or not id_matched(d, fm):
                    continue
                key = str(fm.get("logical_session") or "")
                if key:
                    keys.add(key)
                segment_ids.update(
                    str(s) for s in fm.get("segments") or [] if s
                )

            for d, fm in folders:
                primary = id_matched(d, fm)
                if not primary and not (
                    fm is not None and is_chain_sibling(fm, keys, segment_ids)
                ):
                    continue
                ev = d / "events.jsonl"
                if not ev.exists() and fm is not None:
                    sid = str(fm.get("source_session") or "")
                    if sid:
                        ev = cfg.weave_dir / "buffer" / f"{sid}.jsonl"
                if not ev.exists():
                    continue
                rank = (
                    primary,
                    bool(extract_prompts(ev)),
                    ev.stat().st_mtime,
                    d.name,
                )
                ranked.append((rank, ev, d, fm))
    ranked.sort(key=lambda t: t[0], reverse=True)
    out: list[tuple[Path, Path | None, dict | None]] = []
    seen: set[Path] = set()
    for _rank, ev, d, fm in ranked:
        if ev not in seen:
            seen.add(ev)
            out.append((ev, d, fm))
    if out:
        return out
    for sid in (session_id, src):
        if sid and (buf := cfg.weave_dir / "buffer" / f"{sid}.jsonl").exists():
            return [(buf, None, None)]
    return []


def _live_buffers(
    cfg: Config, session_id: str, chain: list[tuple[Path, Path | None, dict | None]]
) -> list[Path]:
    """The logical session's live buffers that exist right now: keyed by the
    id passed in, by its source UUID when it is a ``ses-`` note id, and by
    every chain member's ``source_session``. Empty when none exists."""
    from thinkweave.core.buffer import buffer_path

    sids = {session_id}
    if session_id.startswith("ses-"):
        sids.add(_source_session_of(cfg, session_id))
    for _ev, _d, fm in chain:
        if fm:
            sids.add(str(fm.get("source_session") or ""))
    return [
        buf for sid in sorted(s for s in sids if s)
        if (buf := buffer_path(cfg.weave_dir, sid)).exists()
    ]


def _source_session_of(cfg: Config, session_note_id: str) -> str:
    """Inverse of :func:`_session_note_id`: map a ``ses-…`` note id to the
    ``source_session`` its decisions are stamped with (the extract input).
    Empty string when unknown — including when the index doesn't exist yet
    (the verdicts step runs before reindex)."""
    from thinkweave.retrieval.search import Search

    try:
        s = Search(config=cfg)
        try:
            row = s.get_note_by_id(session_note_id)
        finally:
            s.close()
    except (FileNotFoundError, sqlite3.Error):
        return ""
    if not row:
        return ""
    try:
        fm = json.loads(row["frontmatter"]) if row.get("frontmatter") else {}
    except json.JSONDecodeError:
        return ""
    return str(fm.get("source_session") or "")


def _record_prompts(
    cfg: Config,
    session_id: str,
    supplied: dict,
    result: WrapFinalizeResult,
    chain: list[tuple[Path, Path | None, dict | None]],
) -> None:
    """The choice between the two ways a session's prompts reach its ledger.

    Hooks wrote them: nothing to add. Else they come from the harness's
    transcript, or from the agent when this machine holds none. Each added event
    names that in ``origin``: ``transcript``, ``agent``, or ``coordinator`` for
    the request that another agent handed over. A second wrap adds what is new.
    """
    from thinkweave.core.buffer import append_event
    from thinkweave.core.events import hook_prompt, iter_jsonl
    from thinkweave.operations.sessions import STARTED
    from thinkweave.operations.transcript_prompts import typed_prompts
    from thinkweave.operations.verdicts import Ledger

    request, texts = supplied.get("request") or "", supplied.get("prompts") or []
    if any(hook_prompt(row) for stream, _folder, _fm in chain for row in iter_jsonl(stream)):
        if request or texts:
            result.warnings.append("prompts: hooks recorded them, so the supplied ones are not used")
        return
    if not chain:
        if request or texts:
            result.errors.append(f"prompts: there is no session {session_id}")
        return
    target, folder, fm = chain[0]
    fm = fm or {}
    ledger = Ledger.read(cfg, str(fm.get("source_session") or session_id), folder)
    started = [
        e for e in ledger.events if e.get("type") == "startup" and e.get("lifecycle") == STARTED
    ]
    if not (started or request or texts):
        return  # not a session of `weave start`: a stub, or an import

    held = [(str(e.get("ts")), e.get("text"), e["origin"])
            for e in ledger.events if e.get("type") == "prompt"]
    harness, thread = str(fm.get("harness") or ""), str(fm.get("harness_session") or "")

    def new_origin(text: str, origin: str) -> str:
        return "coordinator" if request.strip() == text.strip() else origin

    typed = typed_prompts(harness, thread)
    new = [
        (p.ts, p.text, new_origin(p.text, "transcript"))
        for p in _of_this_session(cfg, typed, ledger, thread)
    ]
    now = datetime.now(timezone.utc)
    if not typed:
        left = Counter(text for _ts, text, origin in held if origin != "transcript")
        for n, text in enumerate(texts):
            if left[text] > 0:
                left[text] -= 1
            else:
                ts = (now + timedelta(microseconds=n)).isoformat()
                new.append((ts, text, new_origin(text, "agent")))
    if request and (request.strip(), "coordinator") not in {
        (text.strip(), origin) for _ts, text, origin in held + new
    }:
        # Handed over when the session began.
        began = started[0]["ts"] if started else now.isoformat()
        new.insert(0, (began, request, "coordinator"))

    for ts, text, origin in new:
        append_event(target, {
            "ts": ts, "type": "prompt", "text": text, "session_id": ledger.session_key,
            "origin": origin,
        }, harness=harness)
        result.prompts_recorded[origin] = result.prompts_recorded.get(origin, 0) + 1
    if not (typed or held or new):
        result.errors.append(
            "prompts: no hook recorded this session and this machine holds no transcript of "
            "it. Pass every user prompt word for word with --prompts"
        )


def _of_this_session(cfg: Config, typed: list, ledger, thread: str) -> list:
    """The prompts of a harness session that belong to this session and that its
    ledger does not hold yet: those after the last one that an earlier session
    took. A harness session can hold several pieces of work, one after the
    other, each with a session of its own."""
    from thinkweave.core.events import parse_ts
    from thinkweave.core.vault import indexed_session_folders

    def prompts(events: list[dict]) -> list[dict]:
        return [e for e in events if e.get("type") == "prompt"]

    def when(ts: object) -> datetime:
        found = parse_ts(str(ts))
        return found if found.tzinfo else found.replace(tzinfo=timezone.utc)

    def began(events: list[dict]) -> datetime:
        return next((when(e.get("ts")) for e in events if e.get("type") == "startup"), when(""))

    if not typed:
        return []
    others = [
        type(ledger).read(cfg, key, folder).events
        for key, folder in indexed_session_folders(cfg, thread).items()
        if key != ledger.session_key
    ]
    mine = began(ledger.events)
    later = [began(events) for events in others if began(events) > mine]
    if later and prompts(ledger.events):
        return []  # wrapped before; what came since belongs to the later one
    floor = max(
        (when(e.get("ts")) for events in others if began(events) < mine
         for e in prompts(events) if e.get("origin") != "agent"),
        default=None,
    )
    taken = {e.get("ts") for events in [ledger.events, *others] for e in prompts(events)}
    return [
        p for p in typed
        if p.ts not in taken
        and (floor is None or when(p.ts) > floor)
        and (not later or when(p.ts) < min(later))
    ]


# The registers the prompt-verdict rail accepts. ``correction`` /
# ``confirmation`` persist as frozen-shape ``feedback`` events (the human
# reward channel); ``probe`` persists as a sibling ``probe`` event that
# ``extract_prompts`` joins back onto the prompt as
# ``classification="probe"`` (probe pressure, /discover, the prompts
# projection). ``neutral`` is not an event — the wrap LLM only lists the
# non-neutral verdicts.
_VERDICT_REGISTERS = frozenset({"correction", "confirmation", "probe"})

#: Characters of prompted text a feedback or probe event carries beside its
#: 120-character ``prompt_ref`` join key. Both writers of that shape —
#: ``wrap-finalize --verdicts`` and ``record_probe`` — cap at it.
FEEDBACK_TEXT_CHARS = 4000


def pin_verdicts(cfg: Config, session_id: str, verdicts: list[dict]) -> WrapFinalizeResult:
    """Label prompts of a running session with the wrap verdict shape — the
    entry point a skill calls to pin a correction to the round before the
    wrap. Stop archives the live buffer into the session folder at the end
    of every turn, so a correction about an earlier turn names a prompt
    that now lives in the archived ``events.jsonl``: the match pool is the
    live buffer plus the session chain the wrap pass walks
    (:func:`_resolve_session_chain`), and each verdict is written to the
    file holding its prompt. Same matching and once-only rule as
    ``finalize_wrap``'s verdicts; a verdict matching nothing is counted
    unmatched and writes nothing."""
    from thinkweave.core.buffer import buffer_path
    from thinkweave.core.harness import active

    result = WrapFinalizeResult(session_id=session_id)
    live = buffer_path(cfg.weave_dir, session_id)
    chain = _resolve_session_chain(cfg, session_id, session_project(cfg, session_id))
    if live not in {ev for ev, _d, _fm in chain}:
        chain.insert(0, (live, None, {"harness": active().id}))
    _append_verdict_events(session_id, verdicts, result, chain)
    return result


def session_project(cfg: Config, session_id: str) -> str:
    """The project whose ``sessions/`` holds this harness session's note;
    ``""`` before the session has a note."""
    from thinkweave.core.vault import VaultManager, find_session_note_by_source

    path = find_session_note_by_source(VaultManager(config=cfg), session_id)
    if path is None:
        return ""
    path = Path(path) if Path(path).is_absolute() else cfg.vault_root / path
    try:
        parts = path.resolve().relative_to(cfg.vault_root.resolve()).parts
    except ValueError:
        return ""
    return parts[1] if len(parts) > 2 and parts[0] == "projects" else ""


def _append_verdict_events(
    session_id: str,
    verdicts: list[dict],
    result: WrapFinalizeResult,
    chain: list[tuple[Path, Path | None, dict | None]],
) -> None:
    """Deterministic half of the async prompt labeler (#101).

    The wrap LLM composes ``[{"prompt": <text-or-prefix>, "register":
    "correction"|"confirmation"|"probe", "about": <referent clause>}, ...]``;
    this matches each verdict against the session's captured prompt events
    (echo-collapsed) and appends ONE event for the single best-matching
    prompt (#181 — a prefix matching several rows must not fan out),
    reusing the prompt event's own ``ts`` so the join back onto the prompt
    is exact.
    ``correction`` / ``confirmation`` write ``feedback`` events; ``probe``
    writes a sibling ``probe`` event that ``extract_prompts`` folds into
    ``Prompt.classification``. A verdict's ``note`` id, when it is about one, goes
    along. Each carries ``prompt_ref`` — the 120-char
    prefix the labeler has always joined on — beside the additive optional
    ``about`` and ``text`` keys: ``text`` is the whole prompt, capped, so a
    quoted correction is readable instead of cut mid-word.

    ``about`` is the grounding clause — WHAT the feedback was about / what
    the probe sought, composed from full session context — so downstream
    consumers (RLVR export, probe distillation) get an explicit referent
    instead of re-inferring one from a 120-char prompt excerpt. The skill
    rules require grounding-or-discard (a verdict whose referent can't be
    named should not be emitted at all), so an absent ``about`` is legal
    but expected to be rare.

    Idempotent: a verdict whose matched prompt already carries the register
    from a previous wrap is skipped outright, so re-wraps never
    double-write nor spill onto sibling prompts.
    """
    from thinkweave.core.buffer import append_event
    from thinkweave.core.events import Prompt, extract_prompts, feedback_events

    if not chain:
        result.verdicts_unmatched = len(verdicts)
        result.errors.append(
            f"verdicts: no events file found for session {session_id}"
        )
        return

    # #180: prompts from EVERY segment of the logical session join the
    # match pool; each verdict event is appended to the file that holds its
    # prompt, so per-file consumers (probe classification in
    # ``extract_prompts``, reprojection) keep working unchanged.
    prompts: list[tuple[Prompt, Path]] = []
    # Two sets with different roles (#181 review): ``preexisting`` holds
    # labels read from the files — a verdict whose candidate already
    # carries the register from a PREVIOUS wrap is a re-wrap duplicate and
    # is skipped outright (falling through would label a prompt the user
    # never judged). ``batch`` holds the prompts labeled in THIS call —
    # keyed by (segment, timestamp, channel), where the channel folds
    # correction/confirmation into ``feedback`` and keeps ``probe``
    # separate (§C5: one prompt takes ONE feedback label per wrap, but a
    # probe label is orthogonal and may ride the same prompt) — and drives
    # the fall-through so repeated same-prefix verdicts in one batch
    # distribute over distinct prompts.
    preexisting: set[tuple[str, str, str]] = set()
    harness_of: dict[Path, str] = {}
    for events_file, _folder, fm in chain:
        harness_of[events_file] = str((fm or {}).get("harness") or "")
        file_prompts = extract_prompts(events_file)
        prompts.extend((p, events_file) for p in file_prompts)
        preexisting.update(
            (r.get("session_id", ""), r.get("ts", ""), r.get("register", ""))
            for r in feedback_events(events_file)
        )
        preexisting.update(
            (p.session_id, p.ts.isoformat(), "probe")
            for p in file_prompts
            if p.classification == "probe"
        )
    # Chronological pool: a needle prefix-matching prompts in two segments
    # claims the earliest one, not whichever file ranked higher (unparsed
    # timestamps sort first — same conservative slot as datetime.min).
    prompts.sort(
        key=lambda pf: (
            pf[0].ts.timestamp()
            if pf[0].ts != datetime.min
            else float("-inf")
        )
    )
    batch: set[tuple[str, str, str]] = set()

    lines: dict[Path, list[dict]] = {}
    # Longest needle first (#181 review): the most specific verdict claims
    # its prompt before a broader prefix can take it — in-batch assignment
    # stops depending on the wrap LLM's verdict order.
    for v in sorted(
        verdicts, key=lambda v: -len(str(v.get("prompt", "")).strip())
    ):
        register = str(v.get("register", "")).strip().lower()
        needle = str(v.get("prompt", "")).strip().lower()
        about = str(v.get("about", "")).strip()
        if register not in _VERDICT_REGISTERS:
            result.errors.append(f"verdicts: invalid register {register!r}")
            continue
        if not needle:
            result.errors.append("verdicts: verdict with empty prompt ref")
            continue
        channel = "probe" if register == "probe" else "feedback"
        matched = [
            (p, f)
            for p, f in prompts
            if p.text.strip().lower().startswith(needle)
        ]
        if not matched:
            result.verdicts_unmatched += 1
            continue
        # #181: one verdict labels one prompt. Duplicate rows of the same
        # text can survive the echo-collapse window (old multi-registration
        # capture, #161) — keep the first row per text. A previously-written
        # label on ANY candidate means this verdict is a re-wrap duplicate:
        # skip it. Otherwise label the first free candidate, preferring an
        # exact text match over a mere prefix match (round 4: the shorter
        # needle may BE a later prompt verbatim), so repeated verdicts on
        # DISTINCT same-prefix prompts distribute (identical-text repeats
        # collapsed above count as skipped).
        first_by_text: dict[tuple[str, str], tuple[Prompt, Path]] = {}
        for p, f in matched:
            first_by_text.setdefault((p.session_id, p.text), (p, f))
        if any(
            (c.session_id, c.ts.isoformat(), register) in preexisting
            for c, _f in first_by_text.values()
        ):
            result.verdicts_skipped += 1
            continue
        candidates = sorted(
            first_by_text.values(),
            key=lambda cf: cf[0].text.strip().lower() != needle,
        )
        p, target = next(
            (
                (c, f)
                for c, f in candidates
                if (c.session_id, c.ts.isoformat(), channel) not in batch
            ),
            (None, None),
        )
        if p is None:
            # Every candidate was taken by this batch — the label is
            # dropped. Worth surfacing, unlike the silent re-wrap skip
            # above, but benign (an LLM-output shape, not a failure): a
            # warning, so the wrap-finalize exit code stays 0.
            result.verdicts_skipped += 1
            result.warnings.append(
                f"verdicts: no unlabeled prompt left for {needle!r}"
                f" ({register})"
            )
            continue
        ts_iso = p.ts.isoformat()
        batch.add((p.session_id, ts_iso, channel))
        event = {
            "ts": ts_iso,
            "type": channel,
            "session_id": p.session_id,
            "prompt_ref": p.text[:120],
            "text": p.text[:FEEDBACK_TEXT_CHARS],
        }
        if register != "probe":
            event["register"] = register
        if about:
            event["about"] = about[:300]
        if v.get("note"):
            event["note"] = str(v["note"])
        lines.setdefault(target, []).append(event)

    for events_file, file_events in lines.items():
        for event in file_events:
            append_event(events_file, event, harness=harness_of.get(events_file, ""))
        result.verdicts_written += len(file_events)


def _record_segments(
    chain: list[tuple[Path, Path | None, dict | None]],
    result: WrapFinalizeResult,
) -> None:
    """Durable chain record (#180): once a wrap sees more than one segment
    UUID, the primary session note gains ``segments: [uuid, ...]`` in
    chronological order — by each segment's earliest prompt timestamp, NOT
    file mtime: the verdict appends that just ran bumped the labeled
    files' mtimes to now (and mtime isn't durable across clone/restore —
    the same argument the resolver's ranking makes). Promptless segments
    sort last. Markdown-truth for later consumers — the task-trace epic
    (#184) keys subagent attribution on the same list — and honoured by
    the resolver, so the chain survives re-wraps even if a segment's
    ``logical_session`` stamp is lost.

    The write UNIONS with the UUIDs already stored on the primary: the
    chain this join resolved can be narrower than the session chain (a
    sibling drops out once its own real wrap runs), and the record
    documents the chain, not one join's span. Merge rule (deterministic):
    members seen this run keep this run's timestamp order; stored-only
    members keep their stored position relative to the shared members
    (inserted after their nearest stored predecessor that survives)."""
    if len(chain) < 2:
        return
    primary = chain[0][1]
    if primary is None or not (primary / "session.md").exists():
        return
    from thinkweave.core.events import extract_prompts
    from thinkweave.core.vault import parse_frontmatter, render_frontmatter

    stamped: list[tuple[float, str]] = []
    for ev, d, fm in chain:
        # Raw buffer files are named by their UUID; a folder without a
        # resolvable UUID never puts a placeholder in the durable list.
        sid = (
            ev.stem
            if d is None
            else str((fm or {}).get("source_session") or "")
        )
        if not sid:
            continue
        prompt_ts = [
            p.ts for p in extract_prompts(ev) if p.ts != datetime.min
        ]
        key = min(prompt_ts).timestamp() if prompt_ts else float("inf")
        stamped.append((key, sid))
    stamped.sort()
    ordered = list(dict.fromkeys(sid for _ts, sid in stamped))
    # Gate on distinct UUIDs, not file count: the #181 force-mint shape is
    # two folders over ONE source UUID — not a multi-segment session.
    if len(ordered) < 2:
        return
    sm = primary / "session.md"
    fm, body = parse_frontmatter(sm.read_text(encoding="utf-8"))
    # Union with the stored record (see docstring): walk the stored list
    # with an insert cursor — a shared member moves the cursor behind
    # itself, a stored-only member is inserted at the cursor.
    stored = fm.get("segments") or []
    pos = 0
    for sid in (str(s) for s in stored if s):
        if sid in ordered:
            pos = ordered.index(sid) + 1
        else:
            ordered.insert(pos, sid)
            pos += 1
    # Direct frontmatter write, controlled-merge semantics: update_note's
    # blind union-merge would freeze a previously stored (possibly wrong)
    # order forever — shared members must take the recomputed chronology.
    if fm.get("segments") != ordered:
        fm["segments"] = ordered
        sm.write_text(
            render_frontmatter(fm) + "\n\n" + body,
            encoding="utf-8",
            newline="\n",
        )
    result.segments = ordered


def _chain_note_ids(
    chain: list[tuple[Path, Path | None, dict | None]], session_id: str
) -> list[str]:
    """Note ids of every chain folder, primary first — the notes whose
    prompts need reprojection after verdicts land (#181: for a force-minted
    ses- id the primary can be the SIBLING note owning the source-UUID
    folder; #180: verdicts land across the whole segment chain). Falls back
    to the input id unchanged when nothing resolves."""
    out: list[str] = []
    for _ev, _d, fm in chain:
        nid = str((fm or {}).get("id") or "")
        if nid and nid not in out:
            out.append(nid)
    return out or [session_id]


_SERVED_LINK_LIMIT = 8


def _lint_citations(cfg: Config, judged: list, result: WrapFinalizeResult) -> None:
    """Warn on decisions this wrap minted whose body cites no note id.

    The RLVR export counts body wikilinks that resolve to a note id
    (:func:`thinkweave.operations.rlvr_export.extract_cited_ids`), so a body
    that links only files carries no citation. Which served note the
    reasoning used is the wrap's call; this rail only says the citation is
    missing and spells out the notes the export would count — the same
    ``served_rows`` lookup, keyed by the decision's own session — as
    ready-made ``[[path|id]]`` links.
    """
    from thinkweave.core.indexer import Indexer
    from thinkweave.operations.rlvr_export import extract_cited_ids, served_rows
    from thinkweave.synthesis.hub import build_id_path_map, reflink

    uncited = [dec for dec, _res in judged if not extract_cited_ids(dec.body)]
    if not uncited:
        return
    for dec in uncited:
        result.warnings.append(
            f"{dec.id} ({dec.title}) cites no note id — link every note its "
            "reasoning used as [[path|id]]; the served ids are in the "
            "session's retrieval_log.jsonl"
        )
    sessions = {str(d.frontmatter.get("source_session") or "") for d in uncited}
    idx = Indexer(config=cfg)
    try:
        served = sorted({
            r["note_id"] for sid in sessions if sid for r in served_rows(idx, sid)
        })
        idmap = build_id_path_map(idx.db)
    finally:
        idx.close()
    if not served:
        return
    links = [reflink(nid, idmap) for nid in served[:_SERVED_LINK_LIMIT]]
    if len(served) > _SERVED_LINK_LIMIT:
        links.append(f"(+{len(served) - _SERVED_LINK_LIMIT} more)")
    result.warnings.append(
        "served to this session, ready to cite: " + ", ".join(links)
    )


def _wrap_landing_gap(
    cfg: Config, session_id: str, chain: list[tuple[Path, Path | None, dict | None]]
) -> tuple[bool, bool, int]:
    """Return ``(processed, work_evidence, derived_landed)`` for a wrapped session.

    Powers the silent-failure rail. A passive Stop-hook can leave a session
    marked ``processed`` while an explicit ``/wrap`` extraction silently no-ops
    (the model saw ``already processed`` and skipped ``force=true``). The old
    tail hid that: it reindexed 0 notes and exited 0.

    - ``processed``: the session note carries ``processed: true``.
    - ``work_evidence``: the note carries non-empty ``commits`` or
      ``files_touched``, or the session's event streams record a file write
      or a commit (a mid-session wrap, before Stop fills the note) — real
      file/code work. A pure Q&A wrap has none, so it never trips the rail.
    - ``derived_landed``: notes that landed with a ``derived_from`` edge onto
      this session (insights + decisions + todos all carry it). ``-1`` when the
      index is unreadable — the caller treats that as "do not fire."
    """
    from thinkweave.retrieval.search import Search

    fm: dict = {}
    for _ev, _d, f in chain:
        if f:
            fm = f
            break

    landed = -1
    try:
        s = Search(config=cfg)
        try:
            row = s.get_note_by_id(session_id)
            if row is None:
                # Caller passed a raw harness UUID — find the note stamped with
                # it as source_session (extract keys derived edges off that).
                found = s.list_notes(
                    note_type="session", source_sessions=[session_id], limit=1
                )
                if found:
                    row = s.get_note_by_id(found[0].id)
            if row is not None:
                try:
                    note_fm = json.loads(row["frontmatter"] or "{}")
                except (json.JSONDecodeError, TypeError):
                    note_fm = {}
                # The derived index is authoritative for commits / files_touched
                # (the chain frontmatter can be sparse in synthetic callers).
                for k in (
                    "processed", "commits", "files_touched",
                    "id", "source_session",
                ):
                    if k in note_fm:
                        fm[k] = note_fm[k]

            ids: set[str] = {session_id}
            for key in ("id", "source_session"):
                v = fm.get(key)
                if v:
                    ids.add(str(v))
            ph = ",".join("?" for _ in ids)
            cur = s.db.execute(
                "SELECT COUNT(DISTINCT source) FROM edges "
                f"WHERE edge_type = 'derived_from' AND target IN ({ph})",
                list(ids),
            ).fetchone()
            landed = int(cur[0]) if cur else 0
        finally:
            s.close()
    except (FileNotFoundError, sqlite3.Error):
        landed = -1

    processed = bool(fm.get("processed"))
    work_evidence = (bool(fm.get("commits")) or bool(fm.get("files_touched"))
                     or _streams_show_work(ev for ev, _d, _f in chain))
    return processed, work_evidence, landed


_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})


def _streams_show_work(streams) -> bool:
    """True when a session's event streams record a file write or a commit.

    The note's ``files_touched``/``commits`` are filled only by the Stop-time
    extract, so a ``/wrap`` mid-session reads them empty; the streams already
    hold the hook's tool events.
    """
    from thinkweave.core.events import iter_jsonl

    for path in streams:
        if not path or not Path(path).exists():
            continue
        for ev in iter_jsonl(Path(path)):
            if ev.get("tool") in _WRITE_TOOLS or ev.get("commit"):
                return True
    return False
