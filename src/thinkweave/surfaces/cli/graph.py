"""``weave graph`` — local graph rendering."""

from __future__ import annotations

import argparse

from thinkweave.core.config import load_config
from thinkweave.surfaces.cli.start import log_read, reading_session


def cmd_graph(args: argparse.Namespace) -> None:
    from thinkweave.operations.retrieval_log import parse_returned_ids
    from thinkweave.retrieval.search import Search

    cfg = load_config()
    session = reading_session(cfg, args)
    s = Search(config=cfg)
    if args.format == "mermaid":
        graph = s.render_graph_mermaid(args.id, depth=args.depth)
    else:
        graph = s.render_graph_text(args.id, depth=args.depth)
    if s.get_note_by_id(args.id):
        asked = {"id": args.id, "depth": args.depth}
        log_read(cfg, session, "graph", asked, parse_returned_ids(graph))
    s.close()
    print(graph)
