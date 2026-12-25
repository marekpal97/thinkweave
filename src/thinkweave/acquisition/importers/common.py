"""Shared helpers for the bulk importers (chatgpt, claude_history, messenger,
transcript).

Two concerns live here so the importers don't each hand-roll them:

1. :class:`ImportManifest` — the idempotency ledger, re-exported from
   :mod:`thinkweave.core.vault` where its implementation lives (so the
   unranked ``onboarding`` package can share it without adding a new
   cross-package edge). Every importer keeps a JSON file under ``weave_dir``
   mapping already-imported source keys to the vault note id/filename they
   produced, so re-running an import skips what's already in the vault. The
   only per-importer difference is the map's field name (``imported_ids`` by
   default, ``imported_urls`` for messenger, ``imported_uuids`` for the
   Claude Code seed), which is a constructor argument.

2. :func:`index_imported_notes` — the single indexing policy (see its
   docstring for the decision + rationale).
"""

from __future__ import annotations

from pathlib import Path

from thinkweave.core.config import Config
from thinkweave.core.vault import ImportManifest

__all__ = ["ImportManifest", "index_imported_notes"]


def index_imported_notes(config: Config, paths: list[Path]) -> dict:
    """Index the notes an import just wrote — the one importer indexing policy.

    **Decision: end-of-run bulk indexing over the exact set of written paths,
    via** :meth:`Indexer.index_paths`, **for every importer.**

    Why this over the two prior divergent behaviours:

    - *Per-file* ``index_file`` right after each ``create_note`` (what
      chatgpt / messenger / transcript did) constructs a fresh ``Indexer``
      (new SQLite connection + schema init + migrations) *and* calls
      ``_rebuild_fts()`` — a full rebuild of the FTS table — on **every**
      note. That is O(N) FTS rebuilds for an N-note import; claude_history
      imports can be thousands of notes, making this quadratic-feeling in
      practice.
    - *Full* ``rebuild(full=True)`` at end (what claude_history did) tears
      down and recomputes every edge and re-reads the *entire* vault, not
      just the imported notes — wasteful when appending into an established
      vault.

    ``index_paths`` is the targeted middle ground: it skips the vault-wide
    ``rglob``, touches only the supplied paths, and rebuilds edges
    (incrementally) and FTS exactly **once** at the end. Cost is
    O(imported notes), independent of vault size.

    Trade-off accepted: notes are not searchable mid-run. Imports are
    batch/offline CLI operations with no concurrent reader, so incremental
    mid-run searchability has no consumer — the per-file FTS-rebuild cost it
    would buy is pure waste.

    Crash window, also accepted: if an import dies mid-run, notes already
    written are in the vault AND marked in the manifest (which must keep
    saving mid-run — duplicate prevention on re-run beats index freshness),
    so a re-run skips them and they stay unindexed until the nightly
    ``/dream`` full rebuild or a manual ``weave index --full``. That is
    benign under the markdown-is-truth / SQLite-is-rebuildable model; do not
    move ``manifest.save()`` after indexing to "fix" it — that would trade
    this benign unindexed-notes window for a malign duplicate-notes-on-rerun
    window. Sidecar projections that only a *full* rebuild
    refreshes (context_served, prompts, co_served) are irrelevant to imported
    historical content (which has no retrieval_log/events sidecars) and are
    healed at cadence by the nightly ``/dream`` full rebuild / ``weave index
    --full``.

    Returns the indexer stats dict (``indexed``/``skipped``/``removed``/
    ``edges``). A no-op when ``paths`` is empty (e.g. a fully idempotent
    re-run).
    """
    # Imported lazily so importing this module stays cheap for callers that
    # only need ImportManifest.
    from thinkweave.core.indexer import Indexer

    if not paths:
        return {"indexed": 0, "skipped": 0, "removed": 0, "edges": 0}

    idx = Indexer(config=config)
    try:
        return idx.index_paths(paths)
    finally:
        idx.close()
