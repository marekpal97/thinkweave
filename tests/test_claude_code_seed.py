"""Tests for the CC-seed importer's cwd → project normalization.

Focus: the path parsing must be separator-agnostic so a Windows-originated
session cwd (``C:\\Users\\x\\repo``) and a POSIX one normalize identically,
regardless of which OS runs the import.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from thinkweave.core.config import UNSCOPED_PROJECT, Config, normalize_project
from thinkweave.core.vault import ImportManifest, VaultManager, parse_frontmatter
from thinkweave.onboarding.claude_code_seed import (
    _build_session_body,
    import_claude_code,
    parse_session,
)


class TestNormalizeProjectPosix:
    def test_simple_repo(self):
        assert normalize_project("/home/u/projects/myrepo") == "myrepo"

    def test_trailing_slash(self):
        assert normalize_project("/home/u/projects/myrepo/") == "myrepo"

    def test_dash_to_underscore(self):
        assert normalize_project("/home/u/My-Cool-Repo") == "my_cool_repo"

    def test_worktree_stripped(self):
        assert (
            normalize_project("/home/u/myrepo/.claude/worktrees/feature-x")
            == "myrepo"
        )

    def test_empty(self):
        assert normalize_project("") == UNSCOPED_PROJECT

    def test_none(self):
        assert normalize_project(None) == UNSCOPED_PROJECT  # type: ignore[arg-type]

    def test_root(self):
        assert normalize_project("/") == UNSCOPED_PROJECT


class TestNormalizeProjectWindows:
    def test_backslash_repo(self):
        assert normalize_project("C:\\Users\\u\\projects\\MyRepo") == "myrepo"

    def test_forward_slash_drive(self):
        assert normalize_project("C:/Users/u/repo-name") == "repo_name"

    def test_trailing_backslash(self):
        assert normalize_project("C:\\Users\\u\\MyRepo\\") == "myrepo"

    def test_worktree_stripped_backslash(self):
        assert (
            normalize_project("C:\\Users\\u\\myrepo\\.claude\\worktrees\\feat")
            == "myrepo"
        )

    def test_bare_drive_root(self):
        assert normalize_project("C:\\") == UNSCOPED_PROJECT


class TestNormalizeProjectHomeGuards:
    def test_homedir_is_unscoped(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(Path, "home", lambda: Path("/home/u"))
        assert normalize_project("/home/u") == UNSCOPED_PROJECT

    def test_dot_claude_under_home_is_unscoped(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(Path, "home", lambda: Path("/home/u"))
        assert normalize_project("/home/u/.claude") == UNSCOPED_PROJECT

    def test_dotfile_dir_is_unscoped(self):
        assert normalize_project("/home/u/.config") == UNSCOPED_PROJECT


# ── CC session importer: ordered turns + shared manifest ───────────────

REPRO_UUID = "11111111-2222-3333-4444-555555555555"


def _cc_event(kind: str, text: str, ts: str) -> dict:
    message = (
        {"content": text}
        if kind == "user"
        else {"content": [{"type": "text", "text": text}]}
    )
    return {
        "type": kind,
        "timestamp": ts,
        "cwd": "/home/u/projects/thinkmesh",
        "gitBranch": "feature/cc-turns",
        "message": message,
    }


def _write_cc_session(projects_root: Path, events: list[dict], stem: str = REPRO_UUID) -> Path:
    project_dir = projects_root / "-home-u-projects-thinkmesh"
    project_dir.mkdir(parents=True, exist_ok=True)
    path = project_dir / f"{stem}.jsonl"
    path.write_text(
        "".join(json.dumps(ev) + "\n" for ev in events), encoding="utf-8"
    )
    return path


def _repro_events() -> list[dict]:
    return [
        _cc_event("user", "Add the parser", "2026-08-01T10:00:00Z"),
        _cc_event("user", "actually also add tests", "2026-08-01T10:00:05Z"),
        _cc_event("assistant", "Added both", "2026-08-01T10:01:00Z"),
        _cc_event("user", "Now run them", "2026-08-01T10:02:00Z"),
        _cc_event("assistant", "All green", "2026-08-01T10:03:00Z"),
    ]


class TestOrderedTurnRendering:
    def test_back_to_back_user_turns_render_in_true_order(self, tmp_path: Path):
        """Reviewer's repro from #133: a double user message must not pull
        every reply onto the wrong request or orphan the tail."""
        path = _write_cc_session(tmp_path / "projects", _repro_events())

        session = parse_session(path)

        assert session is not None
        assert session.turns == [
            ("user", "Add the parser"),
            ("user", "actually also add tests"),
            ("assistant", "Added both"),
            ("user", "Now run them"),
            ("assistant", "All green"),
        ]
        assert session.user_turns == ["Add the parser", "actually also add tests", "Now run them"]
        assert session.assistant_turns == ["Added both", "All green"]
        assert _build_session_body(session) == (
            f"## Source\n\n"
            f"Imported from Claude Code session `{REPRO_UUID}`.\n"
            f"Original cwd: `/home/u/projects/thinkmesh`\n"
            f"Git branch at session start: `feature/cc-turns`\n\n"
            f"## Transcript\n\n"
            f"### User (turn 1)\n\nAdd the parser\n\n"
            f"### User (turn 2)\n\nactually also add tests\n\n"
            f"### Assistant (turn 1)\n\nAdded both\n\n"
            f"### User (turn 3)\n\nNow run them\n\n"
            f"### Assistant (turn 2)\n\nAll green\n"
        )

    def test_alternating_turns_keep_byte_stable_shape(self, tmp_path: Path):
        """Existing alternating imports must render exactly as before."""
        events = [
            _cc_event("user", "first ask", "2026-08-01T10:00:00Z"),
            _cc_event("assistant", "first reply", "2026-08-01T10:01:00Z"),
            _cc_event("user", "second ask", "2026-08-01T10:02:00Z"),
            _cc_event("assistant", "second reply", "2026-08-01T10:03:00Z"),
        ]
        path = _write_cc_session(tmp_path / "projects", events)

        session = parse_session(path)

        assert session is not None
        assert _build_session_body(session) == (
            f"## Source\n\n"
            f"Imported from Claude Code session `{REPRO_UUID}`.\n"
            f"Original cwd: `/home/u/projects/thinkmesh`\n"
            f"Git branch at session start: `feature/cc-turns`\n\n"
            f"## Transcript\n\n"
            f"### User (turn 1)\n\nfirst ask\n\n"
            f"### Assistant (turn 1)\n\nfirst reply\n\n"
            f"### User (turn 2)\n\nsecond ask\n\n"
            f"### Assistant (turn 2)\n\nsecond reply\n"
        )

    def test_materialized_note_counts_match_ordered_turns(self, tmp_path: Path):
        cfg = Config(vault_root=tmp_path / "vault")
        VaultManager(config=cfg).ensure_dirs()
        projects_root = _write_cc_session(tmp_path / "projects", _repro_events()).parent.parent

        stats = import_claude_code(cfg, sessions_root=projects_root)

        assert stats["materialized"] == 1
        notes = list((cfg.vault_root / "projects").rglob("sessions/*/session.md"))
        assert len(notes) == 1
        fm, body = parse_frontmatter(notes[0].read_text(encoding="utf-8"))
        assert fm["user_turn_count"] == 3
        assert fm["assistant_turn_count"] == 2
        assert "### User (turn 2)\n\nactually also add tests" in body
        assert body.index("actually also add tests") < body.index("### Assistant (turn 1)")


class TestImportManifestIntegration:
    def test_default_manifest_path_is_unchanged(self, tmp_path: Path):
        cfg = Config(vault_root=tmp_path / "vault")
        VaultManager(config=cfg).ensure_dirs()
        projects_root = _write_cc_session(tmp_path / "projects", _repro_events()).parent.parent

        import_claude_code(cfg, sessions_root=projects_root)

        path = cfg.vault_root / ".weave" / "onboarding" / "claude_code.json"
        assert path.exists()
        raw = json.loads(path.read_text(encoding="utf-8"))
        assert raw["version"] == 1
        assert set(raw["imported_uuids"]) == {REPRO_UUID}

    def test_manifest_honours_weave_dir_override(self, tmp_path: Path):
        vault_root = tmp_path / "vault"
        weave_dir = tmp_path / "custom-weave"
        cfg = Config(vault_root=vault_root, weave_dir_override=weave_dir)
        VaultManager(config=cfg).ensure_dirs()
        projects_root = _write_cc_session(tmp_path / "projects", _repro_events()).parent.parent

        stats = import_claude_code(cfg, sessions_root=projects_root)

        assert stats["materialized"] == 1
        manifest_path = weave_dir / "onboarding" / "claude_code.json"
        assert manifest_path.exists()
        assert not (vault_root / ".weave" / "onboarding" / "claude_code.json").exists()
        assert set(json.loads(manifest_path.read_text(encoding="utf-8"))["imported_uuids"]) == {
            REPRO_UUID
        }
        again = import_claude_code(cfg, sessions_root=projects_root)
        assert again["materialized"] == 0
        assert again["skipped_already_imported"] == 1

    def test_existing_manifest_entries_are_honoured(self, tmp_path: Path):
        cfg = Config(vault_root=tmp_path / "vault")
        manifest_path = cfg.vault_root / ".weave" / "onboarding" / "claude_code.json"
        manifest_path.parent.mkdir(parents=True)
        manifest_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "imported_uuids": {
                        REPRO_UUID: {
                            "note_id": "ses-abc123",
                            "project": "thinkmesh",
                            "ts": "2026-08-01T10:05:00+00:00",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        projects_root = _write_cc_session(tmp_path / "projects", _repro_events()).parent.parent

        stats = import_claude_code(cfg, sessions_root=projects_root)

        assert stats["materialized"] == 0
        assert stats["skipped_already_imported"] == 1

    def test_shared_import_manifest_is_the_only_implementation(self):
        import thinkweave.onboarding.claude_code_seed as cc

        assert not hasattr(cc, "load_manifest")
        assert not hasattr(cc, "save_manifest")
        assert cc.ImportManifest is ImportManifest
