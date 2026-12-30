"""The round manifest: which policy a stint of work ran under.

``collect`` is the one producer. Its dict is the ``manifest`` round field
(``task_contract._ROUND_CHECKERS``): the rsi-rail repo's commit and dirty
flag when a repo is configured, the harness that ran the stint, and the
reader versions — the thinkweave commit (or its package version),
the funloops commit the installed ``devloop`` was pinned to, the plugin
versions a dev-link exposes to each harness, and the git repo the stint ran
in (``project``: its root, commit and dirty flag), whose committed texts the
agent read beside the rail's.

The harness readout (dec-4f158b58) rides along: the handful of settings
values that change how the agent behaves (``harness_settings``), the hook
events registered once the rail's ``hooks/hooks.toml`` is rendered
(``hook_events``) with the foreign hooks beside them (``foreign``), the
profile's hook literals, and what was in force against them (``effective``:
per-event budgets and the context cap as ``min(rail knob, literal)``, and
the Stop nudge's state; dec-4f158b58 layer 1, dec-6d5f1913). The System 1
question sets turned on ride along too (``verdicts``), each with the
backend, model and ``accept`` its knobs name. Witnessed, never held: the settings file is the
harness's own, rewritten with machine state, so the round records what it
said rather than the rail owning it.
Permissions and env are deliberately left out.
"""

from __future__ import annotations

import json
import re
import subprocess
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

import thinkweave
from thinkweave.core import rail_hooks
from thinkweave.core._utils import git_stdout
from thinkweave.core.config import Hooks
from thinkweave.core.harness import PROFILES, HarnessProfile, active, lookup

_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")


#: The settings keys the readout witnesses: the ones that change how the
#: agent behaves, not machine state, permissions or env.
HARNESS_SETTINGS_KEYS = ("model", "effortLevel", "outputStyle", "tui")


def collect(cfg, harness: str, *, model: str = "", cwd: str = "", hooks: bool = True) -> dict:
    """The manifest for a stint starting now, under ``harness``. ``model``
    is the one the harness reported running (a hook input's ``model``); it
    wins over the settings file's. ``cwd`` is the directory the stint works
    in, the process's own when empty. Without ``hooks`` none ran, so the
    manifest names no hook event and no hook value in force. A configured rsi-rail that is not a
    committed git repo raises ``RuntimeError``: a round cannot name a
    policy that does not exist."""
    manifest = {"harness": harness, "readers": _readers(cwd)}
    if cfg.rsi_rail:
        manifest["rsi_rail"] = _rail(Path(cfg.rsi_rail))
    profile = _profile(harness)
    if settings := _harness_settings(profile, model):
        manifest["harness_settings"] = settings
    if not hooks:
        manifest["hook_events"] = []
    elif profile is not None:
        events, foreign = _registrations(cfg, profile)
        if events:
            manifest["hook_events"] = events
        if foreign:
            manifest["foreign"] = foreign
        if literals := _literals(profile):
            manifest["literals"] = literals
        manifest["effective"] = _effective(cfg, profile)
    if question_sets := _question_sets(cfg):
        manifest["verdicts"] = question_sets
    return manifest


def _question_sets(cfg) -> list[dict]:
    """The question sets in force under ``cfg``'s ``[verdicts.<question_set>]``
    knobs: one row per question set turned on, by name. An empty ``backend`` or
    ``model`` is the ``api.yaml`` default."""
    question_sets = getattr(getattr(cfg, "verdicts", None), "question_set", None) or {}
    return [
        {"question_set": name, "backend": s.backend, "model": s.model, "accept": s.accept}
        for name, s in sorted(question_sets.items())
        if s.enabled
    ]


def _profile(harness: str) -> HarnessProfile | None:
    """The running profile when it is ``harness``, else the registered one."""
    running = active()
    return running if running.id == harness else lookup(harness)


def _registrations(cfg, profile: HarnessProfile) -> tuple[list[str], list[dict]]:
    """The registration set in force on ``profile`` (dec-4f158b58 layers 2
    and 3): the hook events it registers once the rsi-rail ``hooks.toml`` is
    rendered (the profile's full mapped list when there is none), and the
    foreign hooks it runs as ``{name, event}`` pairs. An invalid rail file
    raises, as a rail that is not a repo does."""
    reg = rail_hooks.read(cfg.rsi_rail)
    owned = rail_hooks.plugin_owned(profile)
    events = rail_hooks.events_in_force(profile, reg, plugin_owned=owned)
    foreign = [
        {"name": f.name, "event": f.event} for f in rail_hooks.foreign_in_force(profile, reg)
    ]
    return events, foreign


def _harness_settings(profile: HarnessProfile | None, model: str) -> dict:
    """The witnessed values of :data:`HARNESS_SETTINGS_KEYS` from the
    profile's settings file, scalars only; ``model`` overrides the file's."""
    data: dict = {}
    if profile is not None:
        try:
            loaded = json.loads(profile.user_settings.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = {}
        if isinstance(loaded, dict):
            data = loaded
    settings = {
        key: data[key]
        for key in HARNESS_SETTINGS_KEYS
        if isinstance(data.get(key), (str, bool, int, float))
    }
    if model:
        settings["model"] = model
    return settings


def _literals(profile: HarnessProfile) -> dict:
    """The profile's hook literals: per-event budgets and the context cap."""
    literals: dict = {}
    if profile.hook_budget_ms:
        literals["hook_budget_ms"] = dict(profile.hook_budget_ms)
    if profile.additional_context_cap_chars is not None:
        literals["additional_context_cap_chars"] = profile.additional_context_cap_chars
    return literals


def _effective(cfg, profile: HarnessProfile) -> dict:
    """The hook values in force on ``profile`` under ``cfg``'s ``[hooks]``
    knobs, so a round names what bounded it, not only the code default."""
    hooks = getattr(cfg, "hooks", None) or Hooks()
    eff = hooks.effective(profile.hook_budget_ms, profile.additional_context_cap_chars)
    out: dict = {"hook_budget_ms": eff.budget_ms}
    if eff.cap_chars is not None:
        out["additional_context_cap_chars"] = eff.cap_chars
    out["nudge"] = eff.nudge
    return out


def _rail(repo: Path) -> dict:
    state = _repo_state(str(repo))
    if state is None:
        raise RuntimeError(
            f"rsi-rail at {repo} is not a git repository with a commit; "
            "the round cannot record which policy it ran under"
        )
    return {**state, "repo": str(repo)}


def _repo_state(directory: str) -> dict | None:
    """``{repo, commit, dirty}`` of the git repo holding ``directory``: its
    root, HEAD, and whether anything is uncommitted. ``None`` outside a repo
    with a commit. A ``git status`` that fails or times out raises
    ``RuntimeError``: an unread working tree is never recorded as clean."""
    repo = git_stdout("rev-parse", "--show-toplevel", cwd=directory)
    commit = git_stdout("rev-parse", "HEAD", cwd=directory)
    if not repo or not _FULL_SHA_RE.fullmatch(commit):
        return None
    try:
        status = subprocess.run(
            ["git", "status", "--porcelain"], capture_output=True, text=True,
            timeout=5, check=True, cwd=directory or None,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            f"git status failed in {repo}; the round cannot record whether "
            "it ran on uncommitted text"
        ) from exc
    return {"repo": repo, "commit": commit, "dirty": bool(status.strip())}


def _readers(cwd: str = "") -> dict:
    readers: dict = {"thinkweave": weave_version()}
    if funloops := _pinned("devloop"):
        readers["funloops"] = funloops
    plugins = {
        name: version for name in PROFILES if (version := _plugin_version(name))
    }
    if plugins:
        readers["plugins"] = plugins
    if project := _repo_state(cwd):
        readers["project"] = project
    return readers


def weave_version() -> str:
    """The weave that runs: the commit of its checkout, or the commit a git
    install was resolved from. An install that names no commit gives the
    package version, which many commits share."""
    return (
        _source_commit(thinkweave.__file__)
        or _pinned("thinkweave")
        or thinkweave.__version__
    )


def _source_commit(module_file: str) -> str:
    """HEAD of the checkout a module runs from; ``""`` for an installed copy."""
    path = Path(module_file).resolve()
    if "site-packages" in path.parts:
        return ""
    return git_stdout("rev-parse", "HEAD", cwd=str(path.parent))


def _pinned(package: str) -> str:
    """The commit a git-installed package was resolved from, else its
    version; ``""`` when it is not installed."""
    try:
        dist = distribution(package)
    except PackageNotFoundError:
        return ""
    try:
        origin = json.loads(dist.read_text("direct_url.json") or "{}")
    except (OSError, json.JSONDecodeError):
        origin = {}
    return str(origin.get("vcs_info", {}).get("commit_id") or dist.version)


def _plugin_version(harness: str) -> str:
    """The version of the thinkweave plugin dev-linked into ``harness``."""
    profile = lookup(harness)
    if profile is None:
        return ""
    try:
        data = json.loads(
            (profile.dev_link / profile.plugin_manifest_relpath).read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return ""
    return str(data.get("version") or "")
