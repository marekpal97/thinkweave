"""``weave sync`` / ``weave sync setup``: the vault's git repository.

Thin wrapper over ``core/vault_git.py``.
"""

from __future__ import annotations

import argparse
import sys

from thinkweave.core import vault_git
from thinkweave.core.config import Config, load_config


def cmd_sync(args: argparse.Namespace) -> None:
    cfg = load_config()
    try:
        if args.sync_action == "setup":
            _setup(cfg, args.remote)
        else:
            _sync(cfg)
    except vault_git.VaultGitError as exc:
        print(f"error: {exc}", file=sys.stderr)
        for path, reason in getattr(exc, "files", {}).items():
            print(f"  conflict: {path}" + (f" ({reason})" if reason else ""), file=sys.stderr)
        sys.exit(1)


def _setup(cfg: Config, remote: str) -> None:
    from thinkweave.synthesis.landing import landing_filenames

    # Regenerated from the index, with the date in them. The state doc may hold
    # text a model wrote, so it is tracked.
    names = landing_filenames(cfg.vault_root)
    generated = [
        f"/projects/*/{names['decisions']}",
        f"/projects/*/{names['backlog']}",
        f"/{names['themes']}",
    ]
    result = vault_git.setup(cfg, generated, remote)
    state = "is now a git repository" if result.created else "was already a git repository"
    print(f"The vault at {cfg.vault_root} {state}.")
    print(f"Imported ChatGPT conversations kept out of git: {result.conversations}")
    print(f"Files the next `weave sync` commits: {result.to_commit}")
    if result.tracked_but_ignored:
        print("Already tracked, although a rule ignores them (`git rm --cached` drops them):")
        for path in result.tracked_but_ignored:
            print(f"  {path}")
    if result.too_large:
        print("Too large for GitHub (over 100 MB); move or ignore these before a sync:")
        for path in result.too_large:
            print(f"  {path}")


def _sync(cfg: Config) -> None:
    from thinkweave.operations.tasks import merge_task_notes

    result = vault_git.sync(cfg, merge_task_notes)
    print(
        f"Committed: {result.committed}, Pulled: {len(result.pulled)}, "
        f"Pushed: {'yes' if result.pushed else 'no'}"
    )
