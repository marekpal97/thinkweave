"""``weave extract``: ``weave_extract`` for an agent without the MCP server.

Thin wrapper over ``operations/extract.py``, which writes for both surfaces.
"""

from __future__ import annotations

import argparse

from thinkweave.core.config import load_config
from thinkweave.surfaces.cli.json_input import read_json_object
from thinkweave.surfaces.cli.start import fail

#: The arguments of the MCP tool that the JSON object may hold.
_FIELDS = {"summary", "insights", "decisions", "plan_path", "plan_summary"}


def cmd_extract(args: argparse.Namespace) -> None:
    from thinkweave.operations.extract import extract_session, format_extract_report
    from thinkweave.operations.sessions import SessionError, current_session

    cfg = load_config()
    payload = read_json_object(args.payload, "extract")
    if unknown := payload.keys() - _FIELDS:
        fail(f"unknown key(s) {', '.join(sorted(unknown))}; the JSON may hold {', '.join(sorted(_FIELDS))}")
    try:
        session = current_session(cfg, args.session)
    except SessionError as exc:
        fail(str(exc))
    if session is None:
        fail("no session is open here; name one with --session, or run `weave start` first")
    out = extract_session(
        cfg, session_id=session.key, force=args.force, project=args.project, **payload
    )
    if out.error or out.skipped_reason:
        fail(out.error or out.skipped_reason)
    print(format_extract_report(out))
