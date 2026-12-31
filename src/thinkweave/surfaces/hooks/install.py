"""Install/uninstall thinkweave hooks into Claude Code settings, and fan
the rsi-rail policy repo out to every registered harness profile.

Merge pattern — reads existing settings, appends hooks,
preserves permissions. Non-destructive.

Hook definitions (events, matchers, commands, timeouts) are DERIVED from
the canonical ``hooks/hooks.json`` at the repo root — the same file the
plugin route loads. This module carries no duplicate of the definitions
(#50); the only per-route transformation is substituting
``${CLAUDE_PLUGIN_ROOT}`` with the absolute repo root.
"""

from __future__ import annotations

import copy
import difflib
import json
import sys
from dataclasses import dataclass
from itertools import zip_longest
from pathlib import Path
from typing import Literal

from thinkweave.core import rail_hooks
from thinkweave.core.fswrite import atomic_write_text, replace_between
from thinkweave.core.harness import CANONICAL_EVENTS, PROFILES, HarnessProfile
from thinkweave.core.harness import active as active_harness
from thinkweave.core.plugin_route import plugin_namespace
from thinkweave.core.rail_hooks import Registration
from thinkweave.core.rail_hooks import canonical_hooks_path as _canonical_hooks_path
from thinkweave.core.rail_hooks import load_canonical_hooks as _load_canonical_hooks
from thinkweave.core.rail_hooks import plugin_owned as _plugin_owned

# Substrings that identify a thinkweave hook command in settings,
# across every historical form this project has written. On reinstall,
# any stored command matching one of these gets rewritten in place to
# the current absolute-path form — so upgrading is always a single
# `weave hooks install` away regardless of which variant is stuck in the
# file.
#
#   - `weave-hook`: console-script name, current form (and the brief
#     bare-name form shipped before absolute-path resolution).
#   - `run_hook.sh`: the original bash wrapper, deleted in favor of the
#     entry point.
#   - `thinkweave.surfaces.hooks.handler`: `python -m thinkweave.surfaces.hooks.handler`
#     entries from even earlier installs.
HOOK_MARKERS = (
    "weave-hook",
    "run_hook.sh",
    "thinkweave.surfaces.hooks.handler",
    "thinkweave.hooks.handler",  # legacy (pre-restructure)
)

# The events whose handler can return `hookSpecificOutput.additionalContext`
# (`_handle_session_start`, `_handle_user_prompt_submit`). Only these carry a
# harness's `additional_context_limit` (see that field on `HarnessProfile` for
# what the limit is derived from): Codex reports a configuration warning when
# the key rides an event that cannot produce additional context.
CONTEXT_EMITTING_EVENTS = ("SessionStart", "UserPromptSubmit")


def _repo_root() -> Path:
    """The absolute repo root — what ``${CLAUDE_PLUGIN_ROOT}`` means on the
    machine route. Always derived from the real checkout (parent of the
    canonical ``hooks/`` dir), never from the content-source override. An
    installed copy holds the definitions but not the launcher they call."""
    root = _canonical_hooks_path().parent.parent
    if not (root / "bin" / "weave-hook-launch").is_file():
        raise FileNotFoundError(
            f"no hook launcher at {root / 'bin'}: hooks must be installed from a "
            "thinkweave repo checkout (plugin or dev clone)."
        )
    return root


def _localize_command(command: str, root: Path) -> str:
    """Per-route transformation, machine route: substitute the plugin-route
    ``${CLAUDE_PLUGIN_ROOT}`` placeholder with the absolute repo root.

    This is the ONLY divergence allowed between what the plugin route loads
    and what ``weave hooks install`` writes. The command still resolves
    ``weave-hook`` at fire time — it invokes the committed
    ``bin/weave-hook-launch`` shim, which runs the same 3-tier uv ladder as
    ``bin/weave-mcp-launch`` (the #47/#52 launcher story) so hooks survive
    the stripped, non-login harness PATH. No interpreter or venv path is
    snapshotted at install time; only the launcher's own committed path is
    made absolute, so a moved/stale venv can no longer break installed hooks.
    """
    return command.replace("${CLAUDE_PLUGIN_ROOT}", str(root))


def _stamp_harness(command: str, profile) -> str:
    """Second per-route transformation: tell the handler which harness fired
    it, by appending the profile's ``harness_flag``.

    Why argv and not :func:`thinkweave.core.harness.active` is
    docs/HARNESSES.md § "Why the handler reads argv, not the profile".
    ``bin/weave-hook-launch`` forwards ``"$@"`` untouched.

    Claude Code's flag is empty — ``hooks/hooks.json`` is authored in its
    shape, so its command is left byte-identical and the plugin route (which
    loads that file directly, unstamped) keeps agreeing with what this writes.
    """
    if not profile.harness_flag:
        return command
    return f"{command} {profile.harness_flag}"


def _windows_command(command: str) -> str:
    """The same hook command, aimed at the native-Windows launcher.

    The canonical command invokes the extensionless POSIX launcher; its `.cmd`
    sibling is the Windows implementation, so the override is the identical
    string with the launcher named explicitly. Everything else — the quoting, the
    phase argument, any ``--harness`` stamp — is untouched, which keeps the two
    spellings from drifting.

    Only the launcher token is rewritten, not every occurrence, so a repo path
    that happens to contain the launcher's name is not mangled.
    """
    for launcher in ("weave-hook-launch", "weave-mcp-launch"):
        if f"{launcher}.cmd" in command:  # already localized
            return command
        if launcher in command:
            return command.replace(launcher, f"{launcher}.cmd", 1)
    return command


def _settings_path(project_dir: str = "") -> Path:
    """Find the project-scope settings file."""
    root = Path(project_dir) if project_dir else Path.cwd()
    return root / active_harness().project_settings_relpath


def _settings_path_for_scope(scope: str, project_dir: str = "") -> Path:
    """Dispatch the settings file target by install scope.

    ``project`` — the legacy default. Writes to the harness's project-scope
    settings file under ``<cwd or project_dir>`` (``.claude/settings.local.json``
    on Claude Code). Fires only inside that project tree.

    ``user`` — machine-scope. Writes the harness's per-user settings file
    (``~/.claude/settings.json`` on Claude Code — note: non-local). Fires in
    every session on this machine. Used by the legacy `/onboard` install path
    to mirror what the plugin manifest provides for free.
    """
    if scope == "project":
        return _settings_path(project_dir)
    if scope == "user":
        return active_harness().user_settings
    raise ValueError(
        f"unknown scope {scope!r}; expected one of: 'project', 'user'"
    )


def _settings_targets(project_dir: str = "") -> list[Path]:
    """Every settings file this module knows how to register hooks in.

    Order-stable and deduped (a harness whose two scopes resolve to one file
    is swept once).
    """
    targets: list[Path] = []
    for scope in ("user", "project"):
        path = _settings_path_for_scope(scope, project_dir)
        if path not in targets:
            targets.append(path)
    return targets


def _converge_to_plugin_ownership(project_dir: str, dry_run: bool) -> None:
    """Strip thinkweave hooks from EVERY settings file, plugin route only.

    The plugin manifest already registers the canonical hooks, so any
    surviving settings-file entry is a second owner and each lifecycle event
    is delivered once per owner (#161). Sweeping only the scope the caller
    happened to name is what let that happen: the machine that reported #161
    carried a machine-scope registration AND a project-local one, and a
    `--scope project` install cleaned the project one while announcing the
    job was done.

    Reports what it actually did — the scopes cleaned, or that there was
    nothing to clean — rather than asserting a cleanup unconditionally.
    """
    cleaned: list[Path] = []
    for target in _settings_targets(project_dir):
        if not target.exists():
            continue
        existing = json.loads(target.read_text(encoding="utf-8"))
        planned = _build_uninstalled_settings(existing)
        if planned == existing:
            continue
        cleaned.append(target)
        if dry_run:
            print(f"Would remove stale manual hooks from: {target}")
            print(_settings_diff(existing, planned, target), end="")
        else:
            atomic_write_text(target, json.dumps(planned, indent=2) + "\n")

    print("The active thinkweave plugin owns lifecycle registration.")
    if not cleaned:
        print("  No stale manual hooks found.")
    elif dry_run:
        print("  Dry run — nothing was written.")
    else:
        for target in cleaned:
            print(f"  Removed stale manual hooks from {target}")
    print("  Remove the plugin first if you want the settings-file route.")


def _build_installed_settings(
    existing: dict,
    hooks_json: str | Path = "",
    registration: Registration | None = None,
    profile: HarnessProfile | None = None,
) -> dict:
    """Return a settings dict with thinkweave hooks merged in.

    Pure function — operates on a deep copy of ``existing``, never mutates
    the input. The hook definitions are DERIVED from the canonical
    ``hooks/hooks.json`` (single authoring place for events, matchers,
    commands, and timeouts — #50); the only transformation applied is
    ``_localize_command``. Merge semantics:

    - every canonical event/matcher entry is ensured (rewrite-in-place of
      any historical thinkweave form via HOOK_MARKERS, else append);
    - foreign hooks are preserved untouched;
    - thinkweave entries under events NO LONGER in the canonical file
      (e.g. the retired PreToolUse phase) are stripped, so reinstalling
      converges stale settings without disturbing anything else.

    ``registration`` is the rsi-rail registration set (dec-4f158b58 layers 2
    and 3): a disabled event's thinkweave entries are stripped, an event
    whose matchers the rail sets gets one entry per matcher, and the rail's
    foreign hooks are registered as ordinary command hooks. The default is
    the canonical set, which leaves this function's output unchanged.
    ``profile`` defaults to the active one; the rail fan-out passes each.
    """
    settings = copy.deepcopy(existing)
    hooks = settings.setdefault("hooks", {})
    canonical = _load_canonical_hooks(hooks_json)
    root = _repo_root()
    profile = profile or active_harness()
    reg = registration or rail_hooks.DEFAULT
    limit = profile.additional_context_limit

    for event, canonical_entries in canonical.items():
        # A canonical event the profile maps to None has no verified native
        # equivalent on this harness — writing its entry would be config
        # that parses and never fires, so it is skipped (and the profile
        # documents the gap as a degradation).
        if event in profile.hook_events and not profile.hook_events[event]:
            continue
        if event in reg.disabled:
            continue  # stripped with the retired phases below
        entries = hooks.setdefault(event, [])
        if event in reg.matchers:
            # The rail's matchers replace the canonical slots: drop any
            # thinkweave entry under a matcher it no longer names (so a
            # narrowed list does not leave the old slot firing), then ensure
            # one entry per named matcher with the canonical command.
            wanted = set(reg.matchers[event])
            for m in reg.matchers[event]:
                wanted.update(_PREVIOUS_MATCHERS.get(m, ()))
            entries[:] = [
                e
                for e in entries
                if e.get("matcher", "") in wanted or not _has_thinkweave_hook(e)
            ]
            canonical_entries = [
                {**canonical_entries[0], "matcher": m} for m in reg.matchers[event]
            ]
        # Slot disambiguation is only needed when one event owns several
        # thinkweave entries (PostToolUse: action gate + MCP gate) — the
        # entry's matcher is the slot key.
        multi = len(canonical_entries) > 1
        for c_entry in canonical_entries:
            matcher = c_entry.get("matcher", "")
            c_hook = c_entry["hooks"][0]
            command = _stamp_harness(
                _localize_command(c_hook["command"], root), profile
            )
            _ensure_hook(
                entries,
                matcher,
                command,
                slot=matcher if multi else None,
                timeout=c_hook.get("timeout"),
                context_limit=(
                    limit if event in CONTEXT_EMITTING_EVENTS else None
                ),
                windows_key=profile.hook_windows_command_key,
                windows_command=_windows_command(command),
            )

    # Retired phases: strip thinkweave entries from any event the
    # canonical file no longer authors (foreign hooks stay).
    for event in list(hooks):
        if event not in canonical or event in reg.disabled:
            _strip_thinkweave_hooks(hooks, event)

    _apply_foreign(settings, reg, profile)
    return settings


def _has_thinkweave_hook(entry: dict) -> bool:
    return any(_is_thinkweave_hook(h.get("command", "")) for h in entry.get("hooks", []))


def _is_rail_hook(command: str, hooks_dir: Path | None) -> bool:
    """True if ``command`` runs a script under the rail's ``hooks/`` folder,
    i.e. it is a foreign hook a rail render wrote (dec-4f158b58 layer 3)."""
    return bool(hooks_dir) and f"{hooks_dir.as_posix()}/" in command


def _apply_foreign(settings: dict, reg: Registration, profile: HarnessProfile) -> None:
    """Converge the rail's foreign hooks in a settings dict, in place: drop
    every entry a previous render wrote, then register each foreign hook the
    profile can carry as an ordinary command hook. Strip-then-append keeps a
    rerun byte-identical; the user's own hooks are never touched."""
    hooks = settings.setdefault("hooks", {})
    if reg.hooks_dir is not None:
        _strip_matching(hooks, lambda c: _is_rail_hook(c, reg.hooks_dir))
    for row in rail_hooks.foreign_in_force(profile, reg):
        hooks.setdefault(row.event, []).append(
            {"matcher": row.matcher, "hooks": [{"type": "command", "command": row.command}]}
        )
    if "hooks" in settings and not hooks:
        del settings["hooks"]


def _strip_matching(hooks: dict, is_ours) -> None:
    """Remove every hook whose command ``is_ours`` from ``hooks`` in place,
    dropping entries and events left empty."""
    for event in list(hooks):
        kept = []
        for entry in hooks[event]:
            inner = [h for h in entry.get("hooks", []) if not is_ours(h.get("command", ""))]
            if inner:
                kept.append({**entry, "hooks": inner})
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]


def _build_uninstalled_settings(existing: dict, rail_hooks_dir: Path | None = None) -> dict:
    """Return a settings dict with thinkweave hooks removed.

    Pure function — mirrors ``_build_installed_settings`` so uninstall and
    its dry-run share one implementation. ``rail_hooks_dir`` also removes the
    foreign hooks a rail render registered from that folder.
    """
    settings = copy.deepcopy(existing)
    hooks = settings.get("hooks", {})
    if rail_hooks_dir is not None:
        _strip_matching(hooks, lambda c: _is_rail_hook(c, rail_hooks_dir))

    # Iterate every event present in the file (not a hardcoded list) so
    # uninstall round-trips any event the canonical hooks.json authors —
    # including ones added after this code shipped.
    for hook_type in list(hooks):
        entries = hooks.get(hook_type, [])
        hooks[hook_type] = [
            entry
            for entry in entries
            if not any(
                _is_thinkweave_hook(h.get("command", ""))
                for h in entry.get("hooks", [])
            )
        ]
        # Clean up empty arrays
        if not hooks[hook_type]:
            del hooks[hook_type]

    if "hooks" in settings and not hooks:
        del settings["hooks"]

    return settings


def _settings_diff(before: dict, after: dict, target: Path) -> str:
    """Unified diff over pretty-printed JSON, suitable for printing."""
    before_text = json.dumps(before, indent=2, sort_keys=False) + "\n"
    after_text = json.dumps(after, indent=2, sort_keys=False) + "\n"
    diff = difflib.unified_diff(
        before_text.splitlines(keepends=True),
        after_text.splitlines(keepends=True),
        fromfile=f"a/{target}",
        tofile=f"b/{target}",
        n=3,
    )
    return "".join(diff)


def _extension_stub_path(profile, scope: str, project_dir: str = "") -> Path:
    """Where the extension-mechanism loader stub lives, per scope.

    ``user`` — the harness's global extensions dir (auto-discovered every
    session). ``project`` — the repo-local extensions dir (auto-discovered
    once the project is trusted)."""
    if scope == "user":
        return profile.plugins_root / "thinkweave.ts"
    root = Path(project_dir) if project_dir else Path.cwd()
    return root / profile.project_plugins_relpath / "thinkweave.ts"


def _extension_stub_text(profile, registration: Registration | None = None) -> str:
    """The one-line loader stub — the ONLY artifact carrying machine state.

    It re-exports the repo's shim module (``hook_extension_source``), so a
    dev-relink or shim edit needs no reinstall and a reinstall rewrites one
    file. The shim resolves the hook launcher relative to its own repo
    location; nothing else is baked in.

    With an rsi-rail registration set that changes anything on this profile
    (dec-4f158b58 layers 2 and 3), the re-export becomes the shim's
    ``withRail`` factory applied to that set: the enabled events, any rail
    matchers, and the foreign hooks with their absolute script paths. A
    second named export would not do: OpenCode calls every export of a
    plugin module as a plugin, and the shim cannot import the stub. The
    stub stays the only artefact carrying machine state."""
    source = (_repo_root() / profile.hook_extension_source).as_posix()
    head = (
        "// installed by thinkweave (`weave hooks install`); a reinstall "
        "overwrites this file.\n"
        "// The shim itself lives in the repo checkout below — add your own "
        "extensions beside\n"
        "// this file, never inside it.\n"
    )
    payload = rail_hooks.stub_payload(profile, registration or rail_hooks.DEFAULT)
    if payload is None:
        return head + f'export {{ default }} from "{source}";\n'
    return (
        head
        + f'import {{ withRail }} from "{source}";\n'
        + f"export default withRail({json.dumps(payload, sort_keys=True)});\n"
    )


def _install_extension_stub(
    profile,
    scope: str,
    project_dir: str,
    dry_run: bool,
    registration: Registration | None = None,
) -> None:
    """``install_hooks``, extension-mechanism variant: write the loader stub.

    Fails loud when the shim source is missing from the checkout — a stub
    pointing at nothing would be config that parses and never fires."""
    source = _repo_root() / profile.hook_extension_source
    if not source.is_file():
        print(
            f"error: shim source {source} not found — the "
            f"{profile.id!r} extension stub would re-export a missing module. "
            "Run from a complete thinkweave checkout.",
            file=sys.stderr,
        )
        sys.exit(1)

    stub = _extension_stub_path(profile, scope, project_dir)
    text = _extension_stub_text(profile, registration)
    if dry_run:
        print(f"Would write: {stub}")
        print(text, end="")
        return
    atomic_write_text(stub, text)
    print(
        f"Hooks installed at {stub} (scope={scope})\n"
        "  SessionStart hook will inject ~7–10k tokens of project context "
        "on the next session."
        + profile.hooks_install_caveat
    )


RAIL_BLOCK_START = "<!-- rsi-rail:start -->"
RAIL_BLOCK_END = "<!-- rsi-rail:end -->"


RailState = Literal[
    "carried",
    "foreign-symlink",
    "foreign-file",
    "dangling",
    "missing",
    "rules-missing",
    "rules-stale",
]

# What the installer does about each state, and the words it prints.
_RAIL_ACTIONS: dict[str, str] = {
    "missing": "link",
    "dangling": "relink",
    "rules-missing": "splice rules into",
    "rules-stale": "splice rules into",
}
_RAIL_SKIPS: dict[str, str] = {
    "foreign-symlink": "a symlink elsewhere, left alone",
    "foreign-file": "not a thinkweave link, left alone",
}


@dataclass(frozen=True)
class RailTarget:
    """One place a rail file is carried: ``link`` is the profile path that
    should resolve to ``target`` in the repo. A ``rules`` target may also be
    carried as a sentinel-wrapped block inside an existing file."""

    link: Path
    target: Path
    kind: Literal["skill", "folder", "rules"]

    @property
    def state(self) -> RailState:
        """Classify the link once: ``carried`` (resolves to the target, or a
        rules file holding the current block), ``foreign-symlink`` (resolves
        elsewhere), ``foreign-file`` (the user's own file or directory),
        ``dangling``, ``missing``, or a rules file with ``rules-missing`` /
        ``rules-stale`` block."""
        link = self.link
        if links_into_rail(link, self.target):
            return "carried"
        if link.is_symlink():
            return "foreign-symlink" if link.exists() else "dangling"
        if not link.exists():
            return "missing"
        if self.kind != "rules" or not link.is_file():
            return "foreign-file"
        text = link.read_text(encoding="utf-8")
        if rules_block(self.target) in text:
            return "carried"
        return "rules-stale" if RAIL_BLOCK_START in text else "rules-missing"

    @property
    def carried(self) -> bool:
        return self.state == "carried"


def install_rail_links(dry_run: bool = False) -> None:
    """Fan the rsi-rail repo out to every registered profile, idempotently.

    Each ``skills/<name>`` folder is linked into the profile's skills dir,
    ``rules/agents`` and ``rules/output-styles`` into the profile's folders of
    those names (when it has them), and ``rules/RULES.md`` into its
    instructions file; an instructions file that
    already holds other content gets the rules spliced in between sentinels
    instead. A link that already resolves into the repo is kept, a dangling
    one is re-pointed, and anything of the user's own is left alone and
    named. Prints one line per change.
    """
    from thinkweave.core.config import load_config

    repo = load_config().rsi_rail
    if repo is None:
        print(
            "No rsi-rail repo configured (THINKWEAVE_RSI_RAIL or the user-scope "
            "rsi_rail key); no policy links to make."
        )
        return
    would = "Would " if dry_run else ""
    changed = current = 0
    print(f"rsi-rail links from {repo}:")
    for entry in rail_targets(repo):
        link, target, state = entry.link, entry.target, entry.state
        if state == "carried":
            current += 1
            continue
        if state in _RAIL_SKIPS:
            print(f"  skipped {link}: {_RAIL_SKIPS[state]}")
            continue
        action = _RAIL_ACTIONS[state]
        changed += 1
        print(f"  {would}{action} {link} -> {target}")
        if dry_run:
            continue
        if state.startswith("rules-"):
            atomic_write_text(link, _with_rules_block(link, target))
            continue
        if state == "dangling":
            link.unlink()
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            link.symlink_to(target)
        except OSError as exc:
            # Windows without the symlink privilege: say so and keep going.
            print(f"  warning: could not link {link} -> {target}: {exc}")
    print(
        f"  {changed} {'to change' if dry_run else 'changed'}, "
        f"{current} already current."
    )


RAIL_RULES_DIR = "rules"
"""The rsi-rail folder holding the rules file and the rule folders
(``agents/``, ``output-styles/``) a harness reads from its user scope."""


def rail_rules(repo: Path) -> Path:
    """The rules file every profile's instructions file carries."""
    return repo / RAIL_RULES_DIR / "RULES.md"


def rail_targets(repo: Path) -> list[RailTarget]:
    """Every place the rail is carried, for every registered profile: one
    ``skill`` target per ``skills/<name>`` folder into ``skills_dir``, one
    ``folder`` target per rule folder the profile names (``agents_dir``,
    ``output_styles_dir``) and the repo holds, then the ``rules`` target into
    ``instructions_file``."""
    skills = sorted(p for p in (repo / "skills").iterdir() if p.is_dir())
    rules_dir = repo / RAIL_RULES_DIR
    targets: list[RailTarget] = []
    for make in PROFILES.values():
        profile = make()
        targets += [
            RailTarget(profile.skills_dir / s.name, s, "skill") for s in skills
        ]
        for link, name in (
            (profile.agents_dir, "agents"),
            (profile.output_styles_dir, "output-styles"),
        ):
            if link is not None and (rules_dir / name).is_dir():
                targets.append(RailTarget(link, rules_dir / name, "folder"))
        targets.append(
            RailTarget(profile.instructions_file, rail_rules(repo), "rules")
        )
    return targets


def links_into_rail(link: Path, target: Path) -> bool:
    """True when ``link`` is a symlink that resolves to ``target``."""
    return link.is_symlink() and link.resolve() == target.resolve()


def rules_block(rules: Path) -> str:
    """The rules file rendered as the sentinel-wrapped block an instructions
    file with other content carries."""
    body = rules.read_text(encoding="utf-8").rstrip()
    return (
        f"{RAIL_BLOCK_START}\n"
        f"<!-- copied from {rules} by `weave hooks install`; edit the repo, "
        "then re-run -->\n"
        f"{body}\n{RAIL_BLOCK_END}"
    )


def _with_rules_block(path: Path, rules: Path) -> str:
    """``path``'s text with the rules block replaced in place or appended."""
    return replace_between(
        path.read_text(encoding="utf-8"),
        RAIL_BLOCK_START,
        RAIL_BLOCK_END,
        rules_block(rules),
        on_missing="append",
    )


# --------------------------------------------------------------------------- #
# rsi-rail hook registrations (dec-4f158b58 layers 2 and 3)
# --------------------------------------------------------------------------- #


def _configured_rail() -> Path | None:
    from thinkweave.core.config import load_config

    return load_config().rsi_rail


def _configured_rail_hooks_dir() -> Path | None:
    """The rail's ``hooks/`` folder, or None — uninstall must still work on a
    machine whose config does not load."""
    try:
        repo = _configured_rail()
    except (FileNotFoundError, ValueError):
        return None
    return Path(repo) / rail_hooks.RAIL_HOOKS_DIR if repo else None


def rail_registration(hooks_json: str | Path = "") -> Registration:
    """The registration set ``<rsi_rail>/hooks/hooks.toml`` declares, read
    against the canonical definitions; the canonical set when no rail or no
    file. Raises ``ValueError`` naming an unknown event, key or script."""
    return rail_hooks.read(_configured_rail(), hooks_json)


@dataclass(frozen=True)
class RenderedHooks:
    """One profile's rail render at user scope: what its file holds now
    (``current``), what the registration set renders (``planned``: a
    settings dict, or a stub's text), and what it cannot carry."""

    profile: HarnessProfile
    path: Path
    current: dict | str
    planned: dict | str
    unrenderable: tuple[str, ...]

    @property
    def stale(self) -> bool:
        return self.current != self.planned

    @property
    def text(self) -> str:
        if isinstance(self.planned, str):
            return self.planned
        return json.dumps(self.planned, indent=2) + "\n"

    def first_difference(self) -> str:
        """The first place the file and the render disagree, in words."""
        if isinstance(self.current, str) or isinstance(self.planned, str):
            for have, want in zip_longest(
                str(self.current).splitlines(),
                str(self.planned).splitlines(),
                fillvalue="",
            ):
                if have != want:
                    return f"has {have[:100]!r}, the rail renders {want[:100]!r}"
            return "text differs"
        have = self.current.get("hooks", {})
        want = self.planned.get("hooks", {})
        for event in [*CANONICAL_EVENTS, *sorted(set(have) | set(want))]:
            if have.get(event) == want.get(event):
                continue
            if event not in want:
                return f"{event} is registered, the rail drops it"
            if event not in have:
                return f"{event} is missing, the rail registers it"
            return f"{event} entries differ from the rail's"
        return "settings differ outside hooks"


def render_rail_hooks(
    profile: HarnessProfile, registration: Registration, hooks_json: str | Path = ""
) -> RenderedHooks | None:
    """Render ``registration`` for one profile at user scope, through its
    mechanism; None when thinkweave's hooks are not installed there (the
    rail never installs hooks into a harness the user has not).

    - ``plugin`` with the plugin active: the plugin's hooks.json stays the
      canonical definitions; the user settings file carries only the
      foreign hooks. Disabled events and matchers are reported as not
      renderable (Claude Code cannot suppress one plugin hook).
    - ``plugin`` without it, and ``file``: the settings file is rendered
      whole from canonical minus disabled, plus foreign.
    - ``extension``: the user-scope loader stub carries the set.
    """
    if not profile.hooks:
        return None
    if profile.hook_mechanism == "extension":
        stub = _extension_stub_path(profile, "user")
        if not stub.is_file():
            return None
        return RenderedHooks(
            profile,
            stub,
            stub.read_text(encoding="utf-8"),
            _extension_stub_text(profile, registration),
            tuple(rail_hooks.unrenderable(profile, registration, plugin_owned=False)),
        )
    path = profile.user_settings
    try:
        existing = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        return None
    if not isinstance(existing, dict):
        return None
    owned = _plugin_owned(profile)
    if owned:
        planned = _build_uninstalled_settings(existing)
        _apply_foreign(planned, registration, profile)
    elif any(
        _has_thinkweave_hook(entry)
        for entries in existing.get("hooks", {}).values()
        for entry in entries
    ):
        planned = _build_installed_settings(
            existing, hooks_json, registration=registration, profile=profile
        )
    else:
        return None
    return RenderedHooks(
        profile,
        path,
        existing,
        planned,
        tuple(rail_hooks.unrenderable(profile, registration, plugin_owned=owned)),
    )


def rail_hook_renders(
    registration: Registration, hooks_json: str | Path = ""
) -> list[RenderedHooks]:
    """:func:`render_rail_hooks` for every registered profile carrying
    thinkweave hooks."""
    renders = []
    for make in PROFILES.values():
        rendered = render_rail_hooks(make(), registration, hooks_json)
        if rendered is not None:
            renders.append(rendered)
    return renders


def rail_hooks_file(registration: Registration) -> Path | None:
    """The rail's ``hooks/hooks.toml`` when it exists, else None."""
    if registration.hooks_dir is None:
        return None
    path = registration.hooks_dir / rail_hooks.RAIL_HOOKS_FILE
    return path if path.is_file() else None


def install_rail_hooks(
    dry_run: bool = False,
    hooks_json: str | Path = "",
    registration: Registration | None = None,
) -> None:
    """Render the rail's ``hooks/hooks.toml`` into every profile that carries
    thinkweave hooks, idempotently — the same fan-out
    :func:`install_rail_links` does for skills and rules. A no-op when the
    rail holds no ``hooks.toml`` (today's behaviour exactly). What a profile
    cannot carry is printed, never dropped silently; the doctor's
    ``rsi-rail hooks`` row reports it too."""
    reg = registration if registration is not None else rail_registration(hooks_json)
    source = rail_hooks_file(reg)
    if source is None:
        return
    would = "Would " if dry_run else ""
    changed = current = 0
    print(f"rsi-rail hooks from {source}:")
    for rendered in rail_hook_renders(reg, hooks_json):
        for problem in rendered.unrenderable:
            print(f"  not renderable on {rendered.profile.id}: {problem}")
        if not rendered.stale:
            current += 1
            continue
        changed += 1
        print(f"  {would}render {rendered.path} ({rendered.profile.id})")
        if not dry_run:
            atomic_write_text(rendered.path, rendered.text)
    print(
        f"  {changed} {'to change' if dry_run else 'changed'}, "
        f"{current} already current."
    )


def install_hooks(
    project_dir: str = "",
    scope: str = "project",
    dry_run: bool = False,
    hooks_json: str = "",
) -> None:
    """Install thinkweave hooks into the chosen Claude Code settings file.

    ``scope`` selects the settings file: ``"project"`` (default — preserves
    the legacy behaviour) writes to ``<project_dir or cwd>/.claude/
    settings.local.json``; ``"user"`` writes to ``~/.claude/settings.json``
    so hooks fire in every Claude Code session on this machine. The
    plugin install path gets global hooks via the plugin manifest; this
    flag is the legacy install path's equivalent.

    When the thinkweave plugin is active it owns registration outright: no
    settings file is written at any scope, and stale manual hooks are swept
    out of *every* scope this module can address — see
    :func:`_converge_to_plugin_ownership`.

    ``dry_run=True`` prints the planned unified diff against the current
    settings file and returns without writing.

    ``hooks_json`` overrides the canonical-definitions source (contract
    tests only); defaults to the repo's ``hooks/hooks.json``.

    Whatever the scope, the configured rsi-rail repo is first fanned out to
    every registered profile (:func:`install_rail_links`), and when it holds
    ``hooks/hooks.toml`` that registration set is applied to this install and
    then rendered into every other profile that already carries thinkweave
    hooks (:func:`install_rail_hooks`, dec-4f158b58). An invalid rail file
    stops the install before anything is written.
    """
    try:
        registration = rail_registration(hooks_json)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
    install_rail_links(dry_run)
    _install_active_profile(project_dir, scope, dry_run, hooks_json, registration)
    install_rail_hooks(dry_run, hooks_json, registration)


def _install_active_profile(
    project_dir: str,
    scope: str,
    dry_run: bool,
    hooks_json: str,
    registration: Registration,
) -> None:
    """:func:`install_hooks` for the active profile, through its mechanism."""
    # Documented degradation (epic #103 anti-goals): a harness without hook
    # support is pointed at manual `/wrap`, not handed a file it never reads.
    profile = active_harness()
    if not profile.hooks:
        # `/wrap` would be advice this harness cannot follow — the E0 rows
        # have no slash commands either. `weave_extract` is what their
        # instructions blocks already tell the model to call.
        print(
            f"error: the {profile.id!r} harness has no lifecycle hooks, so there is\n"
            "nothing to install. Have the session call the `weave_extract` MCP tool\n"
            "before it ends instead — it does the same extraction the Stop hook\n"
            "would trigger.",
            file=sys.stderr,
        )
        sys.exit(1)

    # An extension-mechanism harness reads no hooks from any settings file:
    # its whole registration is the loader stub in its extensions dir.
    if profile.hook_mechanism == "extension":
        _install_extension_stub(profile, scope, project_dir, dry_run, registration)
        return

    # A plugin-mechanism harness loads the canonical hooks file from its
    # active plugin, which then owns registration outright — a second
    # settings-file registration would deliver every event twice.
    if profile.hook_mechanism == "plugin" and plugin_namespace(
        manifest=profile.installed_plugins,
        dev_link=profile.dev_link,
    ):
        _converge_to_plugin_ownership(project_dir, dry_run)
        return

    # Same "never write a file that can't fire" rule, one scope down. Refused
    # on the install side only: `uninstall --scope project` is exactly how a
    # user clears the stray repo-local entries `weave doctor --mcp` flags, so
    # refusing there would block the remedy with install-phrased advice.
    if scope == "project" and profile.hooks_global_only:
        print(
            f"error: the {profile.id!r} harness only fires hooks declared in its\n"
            f"machine-scope file ({profile.user_settings}). A repo-local entry is\n"
            "accepted by the config parser and then silently never runs.\n"
            "Install with `--scope user` instead.",
            file=sys.stderr,
        )
        sys.exit(1)

    settings_path = _settings_path_for_scope(scope, project_dir)

    # Read existing settings (no parent mkdir yet — dry-run must not
    # create the .claude directory either).
    existing: dict = {}
    if settings_path.exists():
        existing = json.loads(settings_path.read_text(encoding="utf-8"))

    planned = _build_installed_settings(
        existing, hooks_json=hooks_json, registration=registration
    )

    if dry_run:
        print(f"Would write: {settings_path}")
        diff = _settings_diff(existing, planned, settings_path)
        if diff:
            print(diff, end="")
        else:
            print("(no changes)")
        return

    atomic_write_text(settings_path, json.dumps(planned, indent=2) + "\n")
    print(
        f"Hooks installed at {settings_path} (scope={scope})\n"
        "  SessionStart hook will inject ~7–10k tokens of project context "
        "on the next session."
        + profile.hooks_install_caveat
    )


def uninstall_hooks(
    project_dir: str = "",
    scope: str = "project",
    dry_run: bool = False,
) -> None:
    """Remove thinkweave hooks from the scoped harness settings file.

    A hooks-less harness is a no-op here, NOT an error like the install side:
    ``weave pause`` uninstalls before removing the MCP entry and writing its
    marker, so exiting would strand pause half-done.
    """
    profile = active_harness()
    if not profile.hooks:
        print("No hooks on this harness — nothing to remove.")
        return
    if profile.hook_mechanism == "extension":
        stub = _extension_stub_path(profile, scope, project_dir)
        if not stub.exists():
            print("No extension stub found.")
            return
        if dry_run:
            print(f"Would remove: {stub}")
            return
        stub.unlink()
        print(f"Hooks removed: {stub} (scope={scope})")
        return
    settings_path = _settings_path_for_scope(scope, project_dir)
    if not settings_path.exists():
        print("No settings file found.")
        return

    existing = json.loads(settings_path.read_text(encoding="utf-8"))
    planned = _build_uninstalled_settings(existing, _configured_rail_hooks_dir())

    if dry_run:
        print(f"Would write: {settings_path}")
        diff = _settings_diff(existing, planned, settings_path)
        if diff:
            print(diff, end="")
        else:
            print("(no changes)")
        return

    atomic_write_text(settings_path, json.dumps(planned, indent=2) + "\n")
    print(f"Hooks removed from {settings_path} (scope={scope})")


def _is_thinkweave_hook(command: str) -> bool:
    """True if `command` is a thinkweave hook in any historical form."""
    if not command:
        return False
    return any(marker in command for marker in HOOK_MARKERS)


def _strip_thinkweave_hooks(hooks: dict, hook_type: str) -> None:
    """Remove every thinkweave entry under `hook_type`, leaving foreign
    hooks untouched. Used to retire a hook phase we no longer install
    (currently PreToolUse) — re-running `weave hooks install` cleans the
    stale entry out of existing settings without disturbing anything else.
    """
    entries = hooks.get(hook_type, [])
    pruned = [
        entry
        for entry in entries
        if not any(
            _is_thinkweave_hook(h.get("command", ""))
            for h in entry.get("hooks", [])
        )
    ]
    if pruned:
        hooks[hook_type] = pruned
    elif hook_type in hooks:
        del hooks[hook_type]


# Canonical matcher → matchers earlier releases wrote for the same slot, so a
# reinstall rewrites the old entry in place (and snaps its matcher) instead of
# appending a second one that would deliver every event twice.
_PREVIOUS_MATCHERS: dict[str, tuple[str, ...]] = {
    # The plugin route names its MCP tools `mcp__plugin_thinkweave_thinkweave__…`.
    "mcp__(plugin_thinkweave_)?thinkweave__.*": ("mcp__thinkweave__.*",),
    "Skill|Write|Edit|Bash": ("Write|Edit|Bash",),
}


def _ensure_hook(
    entries: list,
    matcher: str,
    command: str,
    *,
    slot: str | None = None,
    timeout: int | None = None,
    context_limit: int | None = None,
    windows_key: str = "",
    windows_command: str = "",
) -> None:
    """Add a hook entry, or rewrite any existing thinkweave hook in place.

    Matches any form this project has ever written (see HOOK_MARKERS),
    so reinstalling always converges to the current canonical form
    regardless of which historical variant is stored in the file.

    ``slot``: when a single hook phase has more than one thinkweave
    entry (PostToolUse owns two — the ``Write|Edit|Bash`` action gate
    and the ``mcp__thinkweave__.*`` MCP gate), we need to disambiguate
    which existing entry to rewrite. The slot is matched by the entry's
    ``matcher`` string, so legacy single-entry installs migrate cleanly:
    the first thinkweave entry that matches the requested slot's
    matcher is rewritten in place; any unmatched-slot install appends a
    fresh entry. With no slot, the first thinkweave entry found is
    rewritten — preserving the original single-matcher contract for
    SessionStart / UserPromptSubmit / Stop, which only ever own one
    entry per phase.
    """
    for entry in entries:
        entry_matcher = entry.get("matcher", "")
        # Slot-aware: only rewrite an entry that already targets this
        # slot. Lets a single phase own multiple thinkweave entries
        # (PostToolUse: action gate + MCP gate) without each install
        # call clobbering the other.
        if slot is not None and entry_matcher not in (matcher, *_PREVIOUS_MATCHERS.get(matcher, ())):
            continue
        for hook in entry.get("hooks", []):
            if _is_thinkweave_hook(hook.get("command", "")):
                hook["command"] = command
                # Snap matcher + timeout to the canonical values too, in case a
                # legacy install wrote a stale matcher or timeout. A canonical
                # entry without a timeout means "inherit the harness default" —
                # drop any stale explicit value.
                if timeout is None:
                    hook.pop("timeout", None)
                else:
                    hook["timeout"] = timeout
                # Same snap-to-canonical rule: a limit left behind by an
                # install under a different harness must not survive.
                if context_limit is None:
                    hook.pop("additionalContextLimit", None)
                else:
                    hook["additionalContextLimit"] = context_limit
                # Same snap-to-canonical rule once more: a Windows override left
                # behind by an install under a different harness must not
                # survive, or Codex's key lingers in a Claude Code settings file
                # that has no idea what it means.
                for stale in ("commandWindows", "command_windows"):
                    if stale != windows_key:
                        hook.pop(stale, None)
                if windows_key and windows_command:
                    hook[windows_key] = windows_command
                entry["matcher"] = matcher
                return

    fresh: dict = {"type": "command", "command": command}
    if timeout is not None:
        fresh["timeout"] = timeout
    if context_limit is not None:
        fresh["additionalContextLimit"] = context_limit
    if windows_key and windows_command:
        fresh[windows_key] = windows_command
    entries.append({"matcher": matcher, "hooks": [fresh]})
