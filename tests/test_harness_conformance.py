"""Conformance suite over every registered ``HarnessProfile`` (issue #191).

The dispatch-contract re-scope (dec-5a076384, amended by dec-2fa074a0): a
profile is pure data, interpreted by one installer + one envelope normaliser +
one write-safety module, and every profile — including a tier-0-only row with
no hooks and no transcript importer — must pass the same parametrised checks.
Expected values for the Pi and OpenCode rows are written out by hand from the
evidence blueprints (n-a1d3beba, n-767d66b4), never recomputed from the
factories under test.
"""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import pytest

from thinkweave.core import harness, harness_docs, mcp_config
from thinkweave.operations import hook_events

REPO_ROOT = Path(__file__).parent.parent
FIXTURES = Path(__file__).parent / "fixtures" / "harness_transcripts"

ALL_IDS = ("claude-code", "codex", "pi", "opencode")

#: The canonical lifecycle vocabulary is authored once, in ``hooks/hooks.json``.
CANONICAL_HOOKS = json.loads(
    (REPO_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8")
)["hooks"]


def _build(profile_id: str, home: Path) -> harness.HarnessProfile:
    # Every factory is dual-use: no-arg derives the real home, an explicit
    # ``home`` sandboxes it — which is what makes the rows conformance-testable.
    return harness.PROFILES[profile_id](home)


@pytest.fixture(params=ALL_IDS)
def profile(request, tmp_path: Path) -> harness.HarnessProfile:
    return _build(request.param, tmp_path / "home")


# --------------------------------------------------------------------------- #
# registry
# --------------------------------------------------------------------------- #


class TestRegistry:
    def test_all_four_profiles_registered(self):
        assert set(harness.PROFILES) == set(ALL_IDS)

    def test_canonical_vocabulary_matches_the_authored_hooks_file(self):
        # ``hooks/hooks.json`` is where the lifecycle vocabulary is authored;
        # the normaliser's constant must never lag it.
        assert set(CANONICAL_HOOKS) == set(hook_events.CANONICAL_EVENTS)


# --------------------------------------------------------------------------- #
# schema invariants — every profile, one parametrisation
# --------------------------------------------------------------------------- #


class TestSchemaInvariants:
    def test_eligibility_is_a_ladder_tier(self, profile):
        assert profile.eligibility in ("E0", "E1", "E2", "E3")

    def test_hook_mechanism_enum_and_hooks_flag_agree(self, profile):
        assert profile.hook_mechanism in ("file", "plugin", "extension", "none")
        assert profile.hooks == (profile.hook_mechanism != "none")

    def test_extension_mechanism_declares_its_shim_source(self, profile):
        # An extension row without a shim path (or vice versa) is a stub the
        # installer cannot write — the same parses-but-never-fires class.
        assert bool(profile.hook_extension_source) == (
            profile.hook_mechanism == "extension"
        )
        if profile.hook_extension_source:
            assert (REPO_ROOT / profile.hook_extension_source).is_file(), (
                f"{profile.id}.hook_extension_source names a missing module"
            )

    def test_native_memory_flag_and_artifact_agree(self, profile):
        # dec-5a076384: the seam gates on a *detected artifact*, so a profile
        # claiming native memory must say where that artifact lives.
        assert profile.native_memory == (
            profile.native_memory_artifact is not None
        )

    def test_hook_event_keys_are_canonical(self, profile):
        assert set(profile.hook_events) <= set(hook_events.CANONICAL_EVENTS)

    def test_identity_fields_are_filled(self, profile):
        assert profile.display_name
        assert profile.detect_dir is not None
        assert profile.transcript_format
        assert profile.session_id_scheme
        assert profile.context_channel
        # Provenance travels as data (review r1): every row says whether its
        # facts were measured or merely declared from a blueprint.
        assert profile.evidence

    def test_session_id_env_declared_per_profile(self, profile):
        # The wrap resolver (`weave session-id`) reads this env var to land on
        # the note the hooks already created; a wrong/absent value is exactly
        # the mint-a-detached-slug fragmentation the field exists to close
        # (Pi 2026-09-08, Codex 2026-09-05). OpenCode exports none itself;
        # its shim's shell.env hook sets OPENCODE_SESSION_ID (2026-10-12).
        expected = {
            "claude-code": ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID"),
            "codex": ("CODEX_SESSION_ID", "CODEX_THREAD_ID"),
            "pi": ("PI_SESSION_ID",),
            "opencode": ("OPENCODE_SESSION_ID",),
        }
        assert profile.session_id_envs == expected[profile.id]
        for name in profile.session_id_envs:
            # Each declared value is an env-var NAME, not a session id.
            assert name.isupper()

    def test_active_harness_session_id_wins_over_a_leaked_one(self, monkeypatch):
        # A Codex shell spawned from a Claude Code session inherits its id.
        monkeypatch.setattr(harness, "_OVERRIDE", None)
        monkeypatch.setenv("THINKWEAVE_HARNESS", "codex")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cc-uuid")
        monkeypatch.setenv("CODEX_SESSION_ID", "codex-uuid")
        assert harness.env_session_id() == "codex-uuid"

    def test_harness_flag_is_empty_or_names_this_harness(self, profile):
        # Claude Code is the authored canonical shape and stays unstamped;
        # every other harness's flag must name itself, never another harness.
        assert profile.harness_flag in ("", f"--harness {profile.id}")
        if profile.id != "claude-code":
            assert profile.harness_flag

    def test_all_home_scoped_paths_stay_under_the_home(
        self, profile, tmp_path: Path
    ):
        home = tmp_path / "home"
        for f in dataclasses.fields(profile):
            value = getattr(profile, f.name)
            if isinstance(value, Path) and value.is_absolute():
                assert value.is_relative_to(home), (
                    f"{profile.id}.{f.name} = {value} escapes the home "
                    f"{home} — a sandboxed caller would write into the real one"
                )
        assert profile.transcript_glob.startswith(str(home))

    def test_mcp_servers_key_declared_and_format_consistent(self, profile):
        assert profile.mcp_servers_key
        # For the harnesses whose key follows the format convention, the
        # declared key and the writer's suffix-derived default must agree —
        # OpenCode is the deliberate exception (JSON file, ``mcp`` key).
        if profile.id in ("claude-code", "codex", "pi"):
            assert profile.mcp_servers_key == mcp_config._servers_key(
                profile.mcp_config
            )

    def test_mcp_entry_shape_is_a_tag_the_interpreter_dispatches_on(self, profile):
        # The shape is profile DATA interpreted by ``mcp_config.canonical`` —
        # a tag outside the interpreter's vocabulary would silently fall
        # nowhere, which is the "config that parses and never fires" failure.
        assert profile.mcp_entry_shape in mcp_config.ENTRY_SHAPES


# --------------------------------------------------------------------------- #
# hand-written expected rows for the two blueprint harnesses
# --------------------------------------------------------------------------- #


class TestPiRow:
    """Facts measured on Pi 0.84.4 (2026-09-03/05) and read from the
    pi-mcp-adapter 2.32.1 source; blueprint n-a1d3beba where still current."""

    def test_install_topology(self, tmp_path: Path):
        p = _build("pi", tmp_path)
        agent = tmp_path / ".pi" / "agent"
        assert p.skills_dir == agent / "skills"
        # Pi core has no MCP client (n-fb74c7d0); the adapter's Pi-global
        # file is mcp.json, and the project file is the standard .mcp.json.
        assert p.mcp_config == agent / "mcp.json"
        assert p.legacy_mcp_config == agent / "settings.json"
        assert p.project_mcp_config_relpath == Path(".mcp.json")
        assert p.instructions_file == agent / "AGENTS.md"
        assert p.user_settings == agent / "settings.json"
        assert p.packages_root == agent / "npm" / "node_modules"

    def test_mcp_uses_native_pi_mcp_exposure(self, tmp_path: Path):
        p = _build("pi", tmp_path)
        # Pi ≥ 1.0 ships native MCP; no extension package, `exposure: direct`
        # so the model sees all 17 tools like built-ins (the `codemode`
        # default hides them — docs/mcp.md §Control tool exposure).
        assert p.mcp_client_package == ""
        assert p.mcp_client_install_cmd == ""
        assert p.mcp_entry_extras == {
            "exposure": "direct",
            "description": "Thinkweave vault memory: search, create, read, link, extract.",
        }

    def test_skills_are_root_file_links(self, tmp_path: Path):
        p = _build("pi", tmp_path)
        assert p.root_file_skills and p.skill_prefix == "/skill:"
        assert not p.ships_skills  # /onboard is Claude-Code-shaped

    def test_codex_invokes_skills_by_dollar_mention(self, tmp_path: Path):
        # docs/HARNESSES.md §Q2: Codex supports `$` mentions for skills.
        assert _build("codex", tmp_path).skill_prefix == "$"

    def test_e3_posture_in_the_instructions_block(self, tmp_path: Path):
        body = _build("pi", tmp_path).instructions_block_body
        assert "NEVER call `weave_extract`" in body
        assert "/skill:wrap" in body
        assert "pi-mcp-adapter" not in body
        assert "native MCP client" in body
        assert "never crawl the filesystem" in body
        assert "{weave} add" in body and "{weave} search" in body

    def test_captured_row_rides_the_extension_shim(self, tmp_path: Path):
        # #114: lifecycle capture ships via the extension stub the installer
        # writes; subagents and headless slash resolution remain honest gaps.
        p = _build("pi", tmp_path)
        assert p.eligibility == "E3"
        assert p.hook_mechanism == "extension" and p.hooks
        assert p.hook_extension_source == "shims/pi/thinkweave-pi.ts"
        assert not p.subagents and not p.headless_slash

    def test_dispatch_shape(self, tmp_path: Path):
        p = _build("pi", tmp_path)
        assert p.headless_argv("hello") == ["pi", "-p", "hello"]

    def test_blueprint_event_map_is_declared(self, tmp_path: Path):
        p = _build("pi", tmp_path)
        assert p.hook_events == {
            "SessionStart": "session_start",
            "UserPromptSubmit": "before_agent_start",
            "PostToolUse": "tool_result",
            # No subagent bus events exist on Pi — the None mappings are the
            # declared refusal, and the profile documents the degradation.
            "SubagentStart": None,
            "SubagentStop": None,
            "Stop": "agent_end",
            # session_compact fires after compaction; no PreCompact (#353).
            "PreCompact": None,
        }


class TestOpenCodeRow:
    """Facts measured on OpenCode 1.19.0 (2026-10-12 probe + shim runs)."""

    def test_install_topology(self, tmp_path: Path):
        p = _build("opencode", tmp_path)
        cfg = tmp_path / ".config" / "opencode"
        assert p.mcp_config == cfg / "opencode.json"
        assert p.mcp_servers_key == "mcp"
        assert p.plugins_root == cfg / "plugins"
        assert p.instructions_file == cfg / "AGENTS.md"

    def test_state_facts(self, tmp_path: Path):
        p = _build("opencode", tmp_path)
        data = tmp_path / ".local" / "share" / "opencode"
        # One store for every session, not a file per session.
        assert p.transcript_glob == str(data / "opencode.db")
        assert p.transcript_format == "sqlite-records"
        assert p.eligibility == "E3"
        assert p.skills_dir == tmp_path / ".config" / "opencode" / "commands"

    def test_dispatch_shape(self, tmp_path: Path):
        p = _build("opencode", tmp_path)
        assert p.headless_argv("hello", bypass=True) == [
            "opencode",
            "run",
            "hello",
            "--auto",
        ]

    def test_stop_maps_only_the_observed_idle_event(self, tmp_path: Path):
        # claude-mem #2462: their plugin subscribed to bus events that never
        # fire and capture was silently dead. session.idle is the one end-of-
        # turn event observed firing (probe 2026-10-12), and it is dated.
        p = _build("opencode", tmp_path)
        assert p.hook_events["Stop"] == "session.idle"
        assert p.fires_verified["Stop"] == "2026-10-12"


# --------------------------------------------------------------------------- #
# events-actually-fire probe (in-repo consistency)
# --------------------------------------------------------------------------- #


class TestEventsFireProbe:
    # ponytail: this probe is an in-repo consistency check — a profile cannot
    # claim more than its own hook wiring supports. The ceiling is that no
    # live harness is launched; the upgrade path is a real fires-probe run
    # per harness recorded into fires_verified by hand, dated.

    def test_fires_verified_only_claims_mapped_events(self, profile):
        mapped = {e for e, native in profile.hook_events.items() if native}
        assert set(profile.fires_verified) <= mapped

    def test_fires_verified_requires_a_hook_mechanism(self, profile):
        if profile.fires_verified:
            assert profile.hook_mechanism != "none"

    def test_hooked_harnesses_map_every_installed_event(self, profile):
        # `weave hooks install` writes an entry per canonical event the
        # profile maps (a None mapping is skipped by the installer); an
        # unmapped event on a hooked harness must be documented as a
        # degradation, never silently absent.
        if profile.hook_mechanism != "none":
            for event in CANONICAL_HOOKS:
                if profile.hook_events.get(event):
                    continue
                assert any(
                    event.lower() in d.capability.lower()
                    for d in profile.degradations
                ), (
                    f"{profile.id} cannot fire {event} and documents no "
                    "degradation for it — a capability silently faked"
                )

    # The dispatch-seam events (SubagentStart/SubagentStop) are dated on
    # Claude Code (live interactive runs, 2026-09-28: single and parallel
    # dispatch, agent_id in both payloads); on Codex they are wired but
    # carry no dated observation yet — fires_verified only ever grows by a
    # real run's evidence, never by wiring.
    DATED_EVENTS = {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"}
    SEAM_EVENTS = {"SubagentStart", "SubagentStop"}

    def test_shipped_harnesses_carry_dated_verification(self, tmp_path: Path):
        cc = _build("claude-code", tmp_path)
        assert set(cc.fires_verified) == self.DATED_EVENTS | self.SEAM_EVENTS
        for event in self.SEAM_EVENTS:
            assert cc.fires_verified[event] == "2026-09-28"
        codex = _build("codex", tmp_path)
        # SessionStart and UserPromptSubmit: observed pre-auth 2026-08-02 and
        # live 2026-09-05. PostToolUse and Stop: raw envelopes captured on
        # 2026-09-07 by a sentinel hook teeing stdin in two headless
        # `codex exec` sessions (01a07a9d-…, 01a07a9e-…; codex-cli 0.146.0) —
        # tests/fixtures/harness_envelopes/codex/envelopes-2026-09-07.jsonl,
        # docs/HARNESSES.md §"2026-09-07 instrumented headless run". All
        # four canonical events are now dated, as on Claude Code.
        assert set(codex.fires_verified) == self.DATED_EVENTS
        assert codex.fires_verified["SessionStart"] >= "2026-09-05"
        assert codex.fires_verified["UserPromptSubmit"] >= "2026-09-05"
        assert codex.fires_verified["PostToolUse"] == "2026-09-07"
        assert codex.fires_verified["Stop"] == "2026-09-07"
        for date in {**cc.fires_verified, **codex.fires_verified}.values():
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", date)


# --------------------------------------------------------------------------- #
# degradations — no capability silently faked
# --------------------------------------------------------------------------- #


class TestDegradations:
    def test_rows_are_well_formed(self, profile):
        for d in profile.degradations:
            assert d.capability and d.note
            assert d.mode in ("documented", "refuse")

    def test_hookless_harness_documents_the_capture_degradation(self, profile):
        if profile.hook_mechanism == "none":
            assert any(
                "hook" in d.capability.lower() for d in profile.degradations
            ), f"{profile.id} has no hooks and no documented degradation for it"

    def test_unmapped_canonical_events_are_documented(self, profile):
        for event, native in profile.hook_events.items():
            if native is None:
                assert any(
                    event.lower() in d.capability.lower()
                    for d in profile.degradations
                ), f"{profile.id} maps {event} to nothing without documenting it"

    def test_a_stop_without_a_final_message_is_documented(self, profile):
        """Claude Code and Codex hand Stop the final answer; a profile naming
        no source says out loud that its ``turn_end`` carries none."""
        expected = {"claude-code": "last_assistant_message",
                    "codex": "last_assistant_message"}
        assert profile.final_message_key == expected.get(profile.id, "")
        if not profile.final_message_key:
            assert any("turn_end" in d.capability for d in profile.degradations)

    def test_rendering_carries_every_note(self, profile):
        rendered = harness_docs.render_degradations(profile)
        if not profile.degradations:
            assert rendered == ""
        for d in profile.degradations:
            assert d.note in rendered
            if d.upstream_ref:
                assert d.upstream_ref in rendered


# --------------------------------------------------------------------------- #
# next-steps output — derived from the profile, degradations out loud
# --------------------------------------------------------------------------- #


class TestNextStepsOutput:
    """dec-5a076384: degrade OUT LOUD at the point of action. The install's
    closing screen must never name a command the profile cannot run (review
    r1: E0 users were handed `weave hooks install` that exits 1 and a
    `weave import pi` argparse rejects) and must render the degradations."""

    def _out(self, profile, monkeypatch, capsys) -> str:
        from thinkweave.surfaces.cli import install as inst

        monkeypatch.setattr(harness, "_OVERRIDE", profile)
        inst._print_next_steps()
        return capsys.readouterr().out

    def test_only_runnable_commands_are_named(self, profile, monkeypatch, capsys):
        out = self._out(profile, monkeypatch, capsys)
        if not profile.hooks:
            assert "weave hooks install" not in out
        if profile.load_transcript_importer() is None:
            assert f"weave import {profile.id}" not in out

    def test_degradations_are_rendered_out_loud(self, profile, monkeypatch, capsys):
        out = self._out(profile, monkeypatch, capsys)
        for d in profile.degradations:
            assert d.note in out

    def test_codex_keeps_its_cli_steps(self, tmp_path: Path, monkeypatch, capsys):
        codex = _build("codex", tmp_path)
        out = self._out(codex, monkeypatch, capsys)
        assert "weave hooks install --scope user --harness codex" in out
        assert "weave import codex --enrich" in out


# --------------------------------------------------------------------------- #
# instructions block — every named CLI fallback must resolve
# --------------------------------------------------------------------------- #


class TestInstructionsBlock:
    """Documented fallback commands rot (review r3): every ``weave …`` CLI
    invocation a rendered instructions block names must resolve — an
    absolute, existing launcher path and a real argparse subcommand. And a
    row whose MCP registration is itself declared-not-verified must name a
    CLI fallback at all: with hooks off and no skills shipped, the block is
    the harness's ONLY persistence path when that entry fails to load."""

    def _render(self, profile, monkeypatch) -> str:
        from thinkweave.surfaces.cli import install as inst

        monkeypatch.setattr(harness, "_OVERRIDE", profile)
        monkeypatch.setattr(inst, "_detect_project_root", lambda: REPO_ROOT)
        return inst._render_claude_md_block()

    @staticmethod
    def _cli_invocations(block: str) -> list[list[str]]:
        # A backtick span whose first token IS the weave launcher (bare or
        # path-shaped). Single tokens like `weave_extract` / `weave_*` are
        # MCP-tool names, not shell commands.
        out = []
        for span in re.findall(r"`([^`\n]+)`", block):
            argv = span.split()
            if argv and Path(argv[0]).name == "weave":
                out.append(argv)
        return out

    def test_every_named_cli_invocation_resolves(self, profile, monkeypatch):
        import argparse

        from thinkweave.surfaces.cli.parser import build_parser

        sub = next(
            a
            for a in build_parser()._actions
            if isinstance(a, argparse._SubParsersAction)
        )
        block = self._render(profile, monkeypatch)
        assert "{weave}" not in block, "unsubstituted launcher placeholder"
        for argv in self._cli_invocations(block):
            cmd = Path(argv[0])
            assert cmd.is_absolute() and cmd.exists(), (
                f"{profile.id}: block names `{argv[0]}` which does not "
                "resolve outside Claude Code's plugin PATH"
            )
            assert len(argv) > 1 and argv[1] in sub.choices, (
                f"{profile.id}: block names `weave {argv[1] if len(argv) > 1 else ''}`, "
                "not a real subcommand — a rotted fallback"
            )

    def test_declared_mcp_rows_name_a_cli_fallback(self, profile, monkeypatch):
        if not any(
            "mcp registration" in d.capability.lower()
            for d in profile.degradations
        ):
            return  # measured rows: hooks and skills cover persistence
        block = self._render(profile, monkeypatch)
        assert self._cli_invocations(block), (
            f"{profile.id}: MCP registration is declared-not-verified and "
            "the instructions block names no CLI fallback — zero "
            "persistence path when the entry fails to load"
        )


# --------------------------------------------------------------------------- #
# MCP config round-trip, in every profile's declared format + key
# --------------------------------------------------------------------------- #


class TestMcpInstallSurface:
    """Driven through the PRODUCTION install/doctor callers, not
    ``mcp_config`` directly — hand-feeding ``servers_key`` into the low-level
    writer is exactly how the missing wire stayed invisible (review r1)."""

    @pytest.fixture
    def inst(self, profile, monkeypatch):
        from thinkweave.surfaces.cli import install as inst

        monkeypatch.setattr(harness, "_OVERRIDE", profile)
        monkeypatch.setattr(inst, "_detect_uv_path", lambda: "/uv")
        return inst

    @staticmethod
    def _doc(path: Path) -> dict:
        import tomllib

        text = path.read_text(encoding="utf-8")
        return tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)

    @staticmethod
    def _install(inst) -> dict:
        import argparse

        entry = inst._build_server_entry(Path("/repo"), None)
        inst._write_mcp_entry(argparse.Namespace(yes=True), entry)
        return entry

    def test_install_writes_under_the_profiles_declared_key(self, profile, inst):
        entry = self._install(inst)
        doc = self._doc(profile.mcp_config)
        assert doc[profile.mcp_servers_key][inst.SERVER_NAME] == entry, (
            f"{profile.id}: entry not under {profile.mcp_servers_key!r} — the "
            "harness will never see this registration"
        )

    def test_doctor_and_removal_read_the_same_key(self, profile, inst):
        from thinkweave.surfaces.cli import mcp_doctor as md

        entry = self._install(inst)
        assert inst._raw_mcp_entry_present()
        path, found = md._entry_from_claude_json()
        assert path == profile.mcp_config and found == entry
        assert inst._remove_mcp_entry()
        assert not inst._raw_mcp_entry_present()

    def test_declared_rows_document_the_unverified_mcp_registration(self, profile):
        # r2 blocker: the written entry BODY is Claude Code's shape; on a row
        # whose evidence is declared-not-verified that is a documented
        # degradation, never an implied success (OpenCode's documented schema
        # wants type local/remote, command as an array, an environment map).
        if profile.evidence.startswith("declared"):
            assert any(
                "mcp registration" in d.capability.lower()
                for d in profile.degradations
            ), f"{profile.id}: declared row with no MCP-registration degradation"

    def test_registration_line_carries_provenance_on_declared_rows_only(
        self, profile, inst, capsys
    ):
        # Pre-create an empty config so the install lands in the
        # "Registered …" branch rather than "Wrote …".
        profile.mcp_config.parent.mkdir(parents=True, exist_ok=True)
        profile.mcp_config.write_text(
            "{}" if profile.mcp_config.suffix == ".json" else "", encoding="utf-8"
        )
        self._install(inst)
        out = capsys.readouterr().out
        line = f"Registered thinkweave MCP server in {profile.mcp_config}"
        if any(
            "mcp registration" in d.capability.lower()
            for d in profile.degradations
        ):
            # The qualifier keys on the degradation, not the evidence prefix:
            # Pi's route is MEASURED — measured to be falsified — and that
            # provenance must ride the success line all the same.
            assert f"{line}. [{profile.evidence}" in out
        else:
            # Rows with a working registration keep the exact pre-#191 line.
            assert f"{line}.\n" in out
            assert profile.evidence not in out

    def test_emitted_body_is_the_harness_documented_schema(self, profile, inst):
        """The entry BODY, per profile, through the production caller.

        Owner decision 2026-08-29 (amending #191's contract under
        dec-2fa074a0's truth-source rule): a harness's own PUBLISHED schema
        counts as a truth source for declared profile data, so the body is
        profile-driven now — live-install parsing stays owed to #114/#195.
        Expected bodies are written out by hand from the blueprints
        (n-a1d3beba §4, n-767d66b4 §4), never recomputed from the shaping
        code under test.
        """
        entry = self._install(inst)
        uv_args = [
            "run", "--no-sync", "--project", "/repo", "--extra", "mcp",
            "python", "-P", "-m", "thinkweave.surfaces.mcp.server",
        ]
        if profile.id == "opencode":
            # opencode.ai/docs/mcp-servers/ (blueprint n-767d66b4 §4):
            # type local|remote, command as ONE array (launcher + argv
            # merged), optional environment map — omitted here because the
            # env is empty. `enabled` is optional too but written: its
            # docs-side default being wrong is the silent
            # registered-but-never-started failure (review r3 advisory).
            assert entry == {
                "type": "local",
                "command": ["/uv", *uv_args],
                "enabled": True,
            }
        elif profile.id == "codex":
            # `codex mcp add`'s own 2026-08-02 output: no type key, empty
            # env omitted (format-level trims, still the split shape).
            assert entry == {"command": "/uv", "args": uv_args}
        elif profile.id == "pi":
            # Pi ≥ 1.0 native MCP (docs/mcp.md): standard split shape Pi
            # reads from mcp.json, plus `exposure: direct` + `description`.
            assert entry == {
                "type": "stdio",
                "command": "/uv",
                "args": uv_args,
                "env": {},
                "exposure": "direct",
                "description": "Thinkweave vault memory: search, create, read, link, extract.",
            }
        else:  # claude-code — the authored split shape.
            assert entry == {
                "type": "stdio",
                "command": "/uv",
                "args": uv_args,
                "env": {},
            }

    def test_opencode_environment_appears_only_when_a_vault_is_baked(
        self, tmp_path: Path, monkeypatch
    ):
        # The docs mark ``environment`` optional (n-767d66b4 §4), so an empty
        # map is omitted — same noise rule the Codex TOML trim applies to
        # ``env``.
        from thinkweave.surfaces.cli import install as inst

        monkeypatch.setattr(
            harness, "_OVERRIDE", _build("opencode", tmp_path / "home")
        )
        monkeypatch.setattr(inst, "_detect_uv_path", lambda: "/uv")
        with_vault = inst._build_server_entry(Path("/repo"), "/v")
        assert with_vault["environment"] == {"THINKWEAVE_VAULT": "/v"}
        bare = inst._build_server_entry(Path("/repo"), None)
        assert "environment" not in bare and "env" not in bare

    def test_foreign_top_level_keys_survive_the_install(self, profile, inst):
        if profile.mcp_config.suffix == ".toml":
            pytest.skip("TOML preservation is pinned byte-level in test_codex_install")
        profile.mcp_config.parent.mkdir(parents=True, exist_ok=True)
        profile.mcp_config.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
        self._install(inst)
        assert self._doc(profile.mcp_config)["theme"] == "dark"


# --------------------------------------------------------------------------- #
# zero per-harness forks outside the interpreter (grep-enforced, AC3)
# --------------------------------------------------------------------------- #


class TestNoHarnessForks:
    def test_no_harness_id_literals_in_branching_positions(self):
        """Consumers branch on capability *data*, never on which harness it
        is — that is the whole contract ("new harness = one profile row").
        The one sanctioned home for id-keyed knowledge is ``core/harness.py``,
        where the rows are authored.

        AST-based, not a regex: any harness-id string literal appearing in a
        comparison (either side, ``in``-tuples included), a ``match`` case, a
        subscript, or a dict key is a fork in some spelling.

        ponytail: a literal laundered through an intermediate constant
        (``CODEX = "codex"; p.id == CODEX``, or a module-level set constant
        used for membership) is not caught; the upgrade path is dataflow
        analysis, which this codebase does not otherwise need.
        """
        import ast

        ids = set(harness.PROFILES)
        # Named allowlist: a provenance TAG an importer stamps onto the notes
        # it creates ("imported", "codex") is vocabulary, not branching — and
        # these modules are the per-harness implementations the profile's
        # entry points name, so id-vocabulary is their job.
        allowed = {
            ("src/thinkweave/onboarding/claude_code_seed.py", "claude-code"),
            ("src/thinkweave/acquisition/importers/codex.py", "codex"),
            ("src/thinkweave/acquisition/importers/pi.py", "pi"),
            ("src/thinkweave/acquisition/importers/opencode.py", "opencode"),
        }
        offenders: list[str] = []

        def literals(node: ast.expr | None):
            if node is None:
                return
            elts = (
                node.elts
                if isinstance(node, (ast.Tuple, ast.List, ast.Set))
                else [node]
            )
            for e in elts:
                if isinstance(e, ast.Constant) and e.value in ids:
                    yield e.value

        for root in (REPO_ROOT / "src" / "thinkweave", REPO_ROOT / "scripts"):
            for py in root.rglob("*.py"):
                if py.name == "harness.py" and py.parent.name == "core":
                    continue
                tree = ast.parse(py.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    hits: list[str] = []
                    if isinstance(node, ast.Compare):
                        for operand in (node.left, *node.comparators):
                            hits += literals(operand)
                    elif isinstance(node, ast.MatchValue):
                        hits += literals(node.value)
                    elif isinstance(node, ast.Subscript):
                        hits += literals(node.slice)
                    elif isinstance(node, ast.Dict):
                        for key in node.keys:
                            hits += literals(key)
                    elif isinstance(node, ast.Call):
                        # A collection literal handed to a call is a fork in
                        # disguise too — argparse ``choices=[…]`` was a live
                        # second source of truth for the importer-backed
                        # harnesses (r2).
                        for arg in (*node.args, *(kw.value for kw in node.keywords)):
                            if isinstance(arg, (ast.Tuple, ast.List, ast.Set)):
                                hits += literals(arg)
                    for value in hits:
                        rel = py.relative_to(REPO_ROOT).as_posix()
                        if (rel, value) in allowed:
                            continue
                        offenders.append(f"{rel}:{node.lineno}: {value!r}")
        assert not offenders, (
            "per-harness fork(s) outside the profile interpreter — express "
            "the fact as profile data instead:\n" + "\n".join(offenders)
        )


# --------------------------------------------------------------------------- #
# hook-envelope round-trip per (harness × event)
# --------------------------------------------------------------------------- #


class TestEnvelopeRoundTrip:
    def test_canonical_envelope_survives_the_native_round_trip(self, profile):
        for event, native in profile.hook_events.items():
            if native is None:
                continue
            envelope = {
                "hook_event_name": event,
                "session_id": "s-1",
                "cwd": "/x",
            }
            wire = hook_events.to_native(profile, envelope)
            assert wire["hook_event_name"] == native
            back = hook_events.to_canonical(profile, wire)
            assert back == envelope

    def test_unknown_native_event_is_refused_not_guessed(self, tmp_path: Path):
        p = _build("pi", tmp_path)
        with pytest.raises(hook_events.UnknownHookEvent):
            hook_events.to_canonical(
                p, {"hook_event_name": "before_provider_headers"}
            )


# --------------------------------------------------------------------------- #
# docs/HARNESSES.md carries the GENERATED capability matrix (AC4)
# --------------------------------------------------------------------------- #


class TestGeneratedHarnessesDoc:
    def test_committed_matrix_matches_the_profiles(self):
        """The capability matrix people read is rendered from the same rows
        the installer runs on — a hand-maintained table is the rot pattern
        the issue names (vercel/memorix/hol-guard)."""
        doc = (REPO_ROOT / "docs" / "HARNESSES.md").read_text(encoding="utf-8")
        start = doc.find(harness_docs.MATRIX_START)
        end = doc.find(harness_docs.MATRIX_END)
        assert start != -1 and end != -1, "generated-matrix sentinels missing"
        committed = doc[start : end + len(harness_docs.MATRIX_END)]
        assert committed == harness_docs.generated_block(), (
            "docs/HARNESSES.md is stale — regenerate with "
            "`uv run python -m thinkweave.core.harness_docs --write`"
        )

    def test_matrix_carries_no_machine_paths(self):
        assert str(Path.home()) not in harness_docs.generated_block()


# --------------------------------------------------------------------------- #
# transcript-parse fixture, per declared format
# --------------------------------------------------------------------------- #


class TestTranscriptFormats:
    """ponytail: the fixture leg is a parse smoke test (plain user/assistant
    turns only), not a per-format record-type check — tool_use, sidechain,
    and compaction records are unexercised. The upgrade path is deeper
    fixtures per format tag when an importer bug motivates them."""

    def test_entry_point_edges_are_recorded(self, profile):
        # The parser/importer refs are dotted strings the package-edge AST
        # contract cannot see (core would otherwise import onboarding), so
        # the exemption is pinned here instead of merely being unobserved.
        allowed = {
            "thinkweave.onboarding.claude_code_seed",
            "thinkweave.acquisition.importers.codex",
            "thinkweave.acquisition.importers.pi",
            "thinkweave.acquisition.importers.opencode",
        }
        for loaded in (
            profile.load_transcript_parser(),
            profile.load_transcript_importer(),
        ):
            if loaded is not None:
                assert loaded.__module__ in allowed

    def test_format_has_a_parser_or_a_documented_degradation(self, profile):
        parser = profile.load_transcript_parser()
        if parser is None:
            assert any(
                "import" in d.capability.lower()
                or "transcript" in d.capability.lower()
                for d in profile.degradations
            ), f"{profile.id}: no parser for {profile.transcript_format!r} and no degradation"

    def test_parser_reads_the_fixture(self, profile, tmp_path: Path):
        parser = profile.load_transcript_parser()
        if parser is None:
            pytest.skip("format has no parser yet (documented degradation)")
        fixtures = sorted(FIXTURES.glob(f"{profile.id}/*"))
        assert fixtures, f"no transcript fixture for {profile.id}"
        session = parser(fixtures[0])
        assert session is not None and session.turn_count >= 2


# --------------------------------------------------------------------------- #
# the task route: digest reader + worker binding, declared or degraded
# --------------------------------------------------------------------------- #


def _task_route_violations(profile: harness.HarnessProfile) -> list[str]:
    """What the task route's profile contract finds wrong with one row."""
    found: list[str] = []
    capabilities = " ".join(d.capability.lower() for d in profile.degradations)
    if profile.digest_reader:
        try:
            reader = profile.load_digest_reader()
        except (ImportError, AttributeError, ValueError) as exc:
            reader = None
            found.append(f"digest reader {profile.digest_reader!r}: {exc}")
        if reader is not None and reader.__module__ != "thinkweave.operations.tasks":
            found.append(f"digest reader lives outside the task route: {reader.__module__}")
    elif "digest" not in capabilities:
        found.append("no digest reader and no digest degradation")
    if not profile.binds_workers and "binding" not in capabilities:
        found.append("no worker binding and no binding degradation")
    return found


class TestTaskRoute:
    def test_every_row_declares_or_degrades_each_capability(self, profile):
        assert _task_route_violations(profile) == []

    def test_an_unresolvable_reader_fails(self, tmp_path: Path):
        row = dataclasses.replace(
            _build("claude-code", tmp_path),
            digest_reader="thinkweave.operations.tasks:no_such_reader",
        )
        assert any("no_such_reader" in v for v in _task_route_violations(row))

    def test_a_missing_reader_without_a_degradation_fails(self, tmp_path: Path):
        row = dataclasses.replace(
            _build("opencode", tmp_path),
            digest_reader="",
            degradations=tuple(
                d for d in _build("opencode", tmp_path).degradations
                if "digest" not in d.capability.lower()
            ),
        )
        assert "no digest reader and no digest degradation" in _task_route_violations(row)

    def test_missing_binding_without_a_degradation_fails(self, tmp_path: Path):
        row = dataclasses.replace(
            _build("claude-code", tmp_path), binds_workers=False
        )
        assert "no worker binding and no binding degradation" in _task_route_violations(row)

    def test_declared_rows(self, tmp_path: Path):
        # Each reads its own transcripts: Claude Code natively, Codex through
        # its prompt hook's transcript path (docs/HARNESSES.md §Codex), Pi through its shim
        # (sessionManager.getSessionFile(), probed live on 0.84.4), OpenCode
        # through its shim's `<store>#<session id>` address (live 2026-10-12).
        rows = {i: _build(i, tmp_path) for i in ALL_IDS}
        assert {i: (bool(p.digest_reader), p.binds_workers) for i, p in rows.items()} == {
            "claude-code": (True, True),
            "codex": (True, True),
            "pi": (True, True),
            "opencode": (True, True),
        }


class TestHiddenSkillPatterns:
    """`weave install --harness opencode` hides the Codex `thinkweave-*`
    projections a dev-link exposes, without touching the user's own rules."""

    def _install(self, monkeypatch, tmp_path: Path, hide: bool) -> Path:
        from thinkweave.surfaces.cli import install

        monkeypatch.setattr(harness, "_OVERRIDE", _build("opencode", tmp_path))
        install._hide_skill_patterns(hide=hide)
        return tmp_path / ".config" / "opencode" / "opencode.json"

    def test_install_denies_and_uninstall_removes(self, monkeypatch, tmp_path: Path):
        import json

        settings = self._install(monkeypatch, tmp_path, hide=True)
        assert json.loads(settings.read_text())["permission"]["skill"] == {"thinkweave-*": "deny"}
        self._install(monkeypatch, tmp_path, hide=False)
        assert "permission" not in json.loads(settings.read_text())

    def test_a_user_rule_is_kept(self, monkeypatch, tmp_path: Path):
        import json

        settings = tmp_path / ".config" / "opencode" / "opencode.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"mcp": {}, "permission": {"skill": {"thinkweave-*": "allow"}}}))
        self._install(monkeypatch, tmp_path, hide=True)
        self._install(monkeypatch, tmp_path, hide=False)
        doc = json.loads(settings.read_text())
        assert doc["permission"]["skill"] == {"thinkweave-*": "allow"} and "mcp" in doc


class TestHookBudgets:
    """A profile's ``hook_budget_ms`` is the number the harness side really
    waits: the shim's ``BUDGET_MS`` literal, or the plugin route's
    ``hooks.json`` timeout. The handler bounds optional work by it, so a
    drifted number would silently reopen the kill-before-deadline gap."""

    REPO = Path(__file__).resolve().parents[1]

    def test_budget_keys_are_canonical_events_with_positive_values(self, profile):
        assert set(profile.hook_budget_ms) <= set(hook_events.CANONICAL_EVENTS)
        for event, ms in profile.hook_budget_ms.items():
            assert isinstance(ms, int) and ms > 0, (profile.id, event, ms)

    def test_shim_budgets_match_the_shim_source(self, profile):
        if profile.hook_mechanism != "extension":
            pytest.skip("no shim")
        source = (self.REPO / profile.hook_extension_source).read_text(encoding="utf-8")
        block = re.search(r"BUDGET_MS = \{(.*?)\}", source, re.S).group(1)
        literal = {m.group(1): int(m.group(2)) for m in re.finditer(r"(\w+): (\d+)", block)}
        assert profile.hook_budget_ms == literal

    @pytest.mark.parametrize("name", ["pi", "opencode"])
    def test_prompt_submit_budget_fits_the_gate(self, name):
        """Six seconds holds the similarity arm and the prompt gate's call."""
        profile = harness.lookup(name)
        source = (self.REPO / profile.hook_extension_source).read_text(encoding="utf-8")
        assert profile.hook_budget_ms["UserPromptSubmit"] == 6000
        assert re.search(r"BUDGET_MS = \{[^}]*UserPromptSubmit: 6000,", source, re.S)

    @pytest.mark.parametrize("name", ["pi", "opencode"])
    def test_session_start_budget_holds_the_pull(self, name):
        from thinkweave.surfaces.hooks import handler

        budget = harness.lookup(name).hook_budget_ms["SessionStart"] / 1000
        assert budget >= handler._PULL_SECONDS + handler._CONTEXT_SECONDS + 2

    def test_plugin_budget_matches_hooks_json(self):
        hooks = json.loads((self.REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        timeouts = {
            event: entry["hooks"][0]["timeout"] * 1000
            for event, entries in hooks["hooks"].items()
            for entry in entries
        }
        cc = harness.claude_code()
        assert {e: cc.hook_budget_ms[e] for e in timeouts} == timeouts
