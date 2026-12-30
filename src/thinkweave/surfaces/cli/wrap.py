"""``weave wrap-finalize`` — deterministic post-extraction tail of ``/wrap``.

The LLM phase of ``/wrap`` (digest distillation + writing the session's
insights/decisions via ``weave_extract``) hands off to this. One Bash call
replaces the ``index → judge → landing → drift → prune`` chain that used to be
~5 separate MCP round-trips, each a model turn.

Used both interactively (the wrap skill runs it after the extraction subagent
returns) and headless (a cron ``claude -p "/wrap"`` catch-up run ends with
``weave wrap-finalize <session_id> --json``).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from thinkweave.surfaces.cli.json_input import read_json_object


def cmd_wrap_finalize(args: argparse.Namespace) -> None:
    # Deliberately resolved at call time: an import-time binding freezes the
    # config before a test (or embedder) can redirect it, and this command
    # writes to the vault that resolution names.
    from thinkweave.core import config as config_module
    from thinkweave.operations.wrap import finalize_wrap, session_project

    cfg = config_module.load_config()
    project = args.project or cfg.default_project or session_project(cfg, args.session_id)
    if not project:
        print(
            "error: project required — pass --project or set THINKWEAVE_PROJECT.",
            file=sys.stderr,
        )
        sys.exit(2)

    verdicts: list[dict] = []
    if getattr(args, "verdicts", ""):
        try:
            verdicts = json.loads(args.verdicts)
        except json.JSONDecodeError as e:
            print(f"error: --verdicts is not valid JSON: {e}", file=sys.stderr)
            sys.exit(2)
        if not isinstance(verdicts, list) or not all(
            isinstance(v, dict) for v in verdicts
        ):
            print(
                "error: --verdicts must be a JSON list of "
                '{"prompt": ..., "register": ...} objects.',
                file=sys.stderr,
            )
            sys.exit(2)

    tasks: dict | None = None
    if getattr(args, "tasks", ""):
        try:
            tasks = json.loads(Path(args.tasks).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            print(
                f"error: --tasks declaration unreadable: {e}", file=sys.stderr
            )
            sys.exit(2)
        if not isinstance(tasks, dict):
            print(
                "error: --tasks must be a JSON object "
                '{"sparsity": ..., "declared": [...]}.',
                file=sys.stderr,
            )
            sys.exit(2)

    prompts: dict | None = None
    if getattr(args, "prompts", ""):
        prompts = read_json_object(args.prompts, "--prompts")
        if (
            not prompts.keys() <= {"request", "prompts"}
            or not isinstance(prompts.get("request", ""), str)
            or not isinstance(prompts.get("prompts", []), list)
            or not all(isinstance(p, str) for p in prompts.get("prompts", []))
        ):
            print('Bad --prompts payload: expected {"request": "...", "prompts": ["...", ...]}')
            sys.exit(1)

    result = finalize_wrap(
        cfg,
        session_id=args.session_id,
        project=project,
        prune=not args.no_prune,
        verdicts=verdicts,
        tasks=tasks,
        allow_empty=getattr(args, "allow_empty", False),
        prompts=prompts,
    )

    if args.json:
        print(json.dumps(result.as_dict(), indent=2))
        sys.exit(1 if result.errors else 0)

    print(f"wrap-finalize · session {result.session_id} · project {project}")
    if result.prompts_recorded:
        counts = ", ".join(f"{n} from {o}" for o, n in sorted(result.prompts_recorded.items()))
        print(f"  prompts: {counts}")
    if result.verdicts_written or result.verdicts_skipped or result.verdicts_unmatched:
        print(
            f"  verdicts: {result.verdicts_written} written, "
            f"{result.verdicts_skipped} skipped, "
            f"{result.verdicts_unmatched} unmatched"
        )
    if result.ex_post_rows:
        print(f"  ex-post: {result.ex_post_rows} verdict row(s)")
    if result.tasks:
        t = result.tasks
        print(
            f"  tasks:   {len(t['minted'])} minted, "
            f"{len(t['appended'])} round(s) appended, "
            f"{len(t['closed'])} closed, {len(t['held_open'])} held open, "
            f"{len(t['orphaned'])} orphaned, "
            f"{len(t['attached'])} child(ren) attached, {t['stamped']} stamped, "
            f"{len(t['moved'])} round(s) moved off, {len(t['reopened'])} reopened"
        )
        for landing in t["landed"]:
            print(
                f"    {landing['task_id']} ← {landing['asked'] or '(no ref)'} "
                f"via {landing['match']}"
            )
        for held in t["held_open"]:
            print(
                f"    {held['task_id']} held open — commit "
                f"{', '.join(held['uncommitted'])} and re-wrap to close"
            )
    if result.orphans_pruned:
        mb = result.orphans_freed_bytes / (1024 * 1024)
        print(f"  prune:   {result.orphans_pruned} orphan folder(s), {mb:.1f} MB freed")
    else:
        print("  prune:   no orphans")
    print(f"  index:   {result.indexed} indexed, {result.removed} removed, {result.edges} edges")
    if result.work_evidence and result.derived_landed == 0:
        # Loud, unmissable banner — the silent-failure rail (#201 follow-up).
        note = "" if getattr(args, "allow_empty", False) else "  (exit 1)"
        print(
            "  ⚠⚠⚠ WRAP LOOKS BROKEN: the session changed files but no "
            f"insights/decisions/todos landed{note}"
        )
        print(
            "        → weave_extract most likely skipped on an "
            "already-processed no-op instead of re-running with force=true."
        )
        print(
            "        → Re-extract with force=true, or pass --allow-empty if "
            "there was genuinely nothing to capture."
        )
    if result.decisions_judged:
        verdicts = ", ".join(f"{v}×{n}" for v, n in sorted(result.verdicts.items()))
        print(f"  judge:   {result.decisions_judged} decision(s) — {verdicts}")
    else:
        print("  judge:   no decisions to judge")
    print(f"  landing: {', '.join(result.landing_written) or '(none)'}")
    if result.drift_text:
        print("  drift (advisory):")
        for line in result.drift_text.splitlines():
            print(f"    {line}")
    if result.timings:
        parts = " · ".join(
            f"{k} {result.timings[k]:.1f}s"
            for k in (
                "verdicts", "tasks", "prune", "index", "judge",
                "landing", "drift",
            )
            if k in result.timings
        )
        if parts:
            print(f"  timing:  {parts}")
    if result.saved_sources:
        print(f"  sources: {', '.join(result.saved_sources)}")
    if result.sync:
        print(f"  sync:    {result.sync}")
    if result.warnings:
        print("  warnings:")
        for w in result.warnings:
            print(f"    ~ {w}")
    if result.errors:
        print("  errors:")
        for e in result.errors:
            print(f"    ! {e}")
        sys.exit(1)
