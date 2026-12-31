"""``weave start``, and the session that later ``weave`` reads are logged to.

Thin wrapper over ``operations/sessions.py``.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import NoReturn

from thinkweave.core import harness, vault_git
from thinkweave.core.config import (
    Config,
    detect_project,
    is_vault_initialized,
    load_config,
    normalize_project_name,
)
from thinkweave.operations import sessions
from thinkweave.operations.vault_sync import sync_vault


def cmd_start(args: argparse.Namespace) -> None:
    cfg = load_config()
    _check_version(cfg)
    if not is_vault_initialized(cfg):
        fail(f"there is no vault at {cfg.vault_root}; set THINKWEAVE_VAULT, or run `weave init`")
    project = _project(cfg, args.project)

    print(_sync(cfg))
    _build_index(cfg)

    name, thread, around = _harness(args.product)
    profile = harness.lookup(name)
    limits = cfg.hooks.effective(
        profile.hook_budget_ms if profile else {},
        profile.additional_context_cap_chars if profile else None,
    )
    # Before the session is opened, so that it does not show up in its own context.
    startup = sessions.startup_context(cfg, project, limits.cap_chars)
    if startup.guard_error:
        print(f"warning: no check for stale memories: {startup.guard_error}", file=sys.stderr)
    session = sessions.open_session(
        cfg, project, harness_name=name, harness_session=thread, around=around, model=args.model
    )
    try:
        sessions.record_startup(cfg, session, startup)
    except RuntimeError as exc:
        print(f"warning: the session does not name what it runs under: {exc}", file=sys.stderr)

    print(f"Project: {project}")
    print(f"Session: {session.key}\n")
    print(startup.text)


def _check_version(cfg: Config) -> None:
    """Stop when the policy repo names another commit of weave than this one."""
    from thinkweave.core.manifest import weave_version

    pin = Path(cfg.rsi_rail, "thinkweave", "weave-version") if cfg.rsi_rail else None
    if pin is None or not pin.exists():
        return
    wanted, running = pin.read_text(encoding="utf-8").strip(), weave_version()
    if running != wanted:
        fail(f"this is weave {running}, but {pin} names {wanted}. Install that one, then start again")


def _project(cfg: Config, named: str) -> str:
    if named:
        return normalize_project_name(named)
    project = detect_project()
    for folder, what in ((cfg.rsi_rail, "policy repo"), (cfg.vault_root, "vault")):
        if folder and project == normalize_project_name(Path(folder).resolve().name):
            fail(
                f"this folder is the {what} ({project}), which is not what the "
                "session is about. Name the project with --project"
            )
    return project


def _sync(cfg: Config) -> str:
    """Sync the vault; one line on what came of it. A session starts either way."""
    if not vault_git.is_git_vault(cfg.vault_root):
        return "Vault: not in git, so nothing was pulled."
    try:
        result, twice = sync_vault(cfg)
    except vault_git.VaultGitError as exc:
        return f"Vault: NOT up to date. {exc}"
    if not result.remote:
        return "Vault: has no remote, so nothing was pulled."
    return "\n".join([f"Vault: up to date, {len(result.pulled)} file(s) pulled.", *twice])


def _build_index(cfg: Config) -> None:
    """Build the index of a fresh clone. An index without a note is one whose
    first build broke off. A sync keeps every other index current."""
    from thinkweave.core.indexer import Indexer

    new = not cfg.index_db.exists()
    indexer = Indexer(config=cfg)
    try:
        if new or indexer.db.execute("SELECT 1 FROM notes LIMIT 1").fetchone() is None:
            print("Building the index...", file=sys.stderr)
            indexer.rebuild()
    finally:
        indexer.close()


def _harness(product: str) -> tuple[str, str, str]:
    """The product this session runs in, its own session id, where known, and the
    session id of a product around it."""
    if product in harness.PROFILES:
        harness.select(product)
    name, thread = harness.env_session()
    if product and product != name:
        return product, "", thread
    return name or product or os.environ.get("THINKWEAVE_HARNESS") or "unknown", thread, ""


def reading_session(cfg: Config, args: argparse.Namespace) -> sessions.Session | None:
    """The session this read is logged to. When it is not clear which one is
    meant, the read answers and is not logged; a wrong name stops it."""
    try:
        return sessions.current_session(cfg, args.session)
    except sessions.UnclearSession as exc:
        print(f"warning: this read is not in any session's log: {exc}", file=sys.stderr)
        return None
    except sessions.SessionError as exc:
        fail(str(exc))


def log_read(
    cfg: Config, session: sessions.Session | None, command: str, args: dict, ids: list[str]
) -> None:
    """Log what a read served. A log that cannot be written never costs the
    agent its answer."""
    from thinkweave.operations.retrieval_log import record_cli_read

    if session is None:
        return
    try:
        record_cli_read(cfg, session, command, args, ids)
    except OSError as exc:
        print(f"warning: this read is not in the session's log: {exc}", file=sys.stderr)


def fail(message: str) -> NoReturn:
    print(f"error: {message}", file=sys.stderr)
    sys.exit(1)
