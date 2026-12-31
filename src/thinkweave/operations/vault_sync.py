"""One sync of the vault with its remote, for every command that runs one.

The git work is ``core/vault_git.py``. This adds what needs the layers above it:
how two versions of a task note combine, and whether the pull brought a source
that this vault already holds.
"""

from __future__ import annotations

from thinkweave.core import vault_git
from thinkweave.core.config import Config


def sync_vault(cfg: Config) -> tuple[vault_git.SyncResult, list[str]]:
    """Sync; what came of it, and one line for each thing to look at: a pulled
    source that was saved here too, and a repository that is not saved. Raises
    :class:`~thinkweave.core.vault_git.VaultGitError`."""
    from thinkweave.operations.tasks import merge_task_notes

    result = vault_git.sync(cfg, merge_task_notes)
    not_saved = [
        f"not saved: {path} is a git repository of its own, and a sync does not look inside"
        for path in result.nested
    ]
    return result, _saved_twice(cfg, result.pulled) + not_saved


def _saved_twice(cfg: Config, pulled: list[str]) -> list[str]:
    """Two machines can save one source before either sees the other's note. Git
    merges both notes; which one stays is for the owner to say."""
    from thinkweave.core.vault import read_session_fm
    from thinkweave.operations.notes import find_existing_source_by_dedup_keys

    lines: dict[frozenset, str] = {}
    for name in pulled:
        fields = read_session_fm(cfg.vault_root / name) if name.endswith(".md") else None
        if not fields or fields.get("type") != "source":
            continue
        pulled_id = str(fields.get("id"))
        twin = find_existing_source_by_dedup_keys(
            cfg, str(fields.get("source_type") or ""), fields, other_than=pulled_id
        )
        if twin:
            line = f"one source, saved twice: {twin} and {pulled_id} ({fields.get('title')})"
            lines.setdefault(frozenset((twin, pulled_id)), line)
    return list(lines.values())
