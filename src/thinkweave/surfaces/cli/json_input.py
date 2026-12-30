"""JSON that a command takes from a file or from stdin."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def read_json_object(source: str, what: str) -> dict:
    """The JSON object in the file ``source``, or on stdin for ``-``. A file avoids
    every layer of shell quoting. Prints what is wrong with ``what`` and exits."""
    try:
        text = sys.stdin.read() if source == "-" else (
            Path(source).expanduser().read_text(encoding="utf-8")
        )
        loaded = json.loads(text)
    except (OSError, ValueError) as e:
        print(f"Bad {what} payload: {e}")
        sys.exit(1)
    if not isinstance(loaded, dict):
        print(f"Bad {what} payload: expected a JSON object")
        sys.exit(1)
    return loaded
