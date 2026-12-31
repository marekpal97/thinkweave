"""The vault as a git repository: setup, sync, ignore rules and the sync lock.

Every git call on the vault lives here. A vault that is not the top level of
its own repository is not a git vault: nothing here runs on it, and it works
as it always did.

A sync never leaves a merge in the live files. It commits what changed,
fetches, merges outside the working tree, checks the result, and only then
moves the live files to it. A move that dies halfway is undone by the next sync
or pull. The index follows before the push.
"""

from __future__ import annotations

import contextlib
import filecmp
import logging
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import yaml

from thinkweave.core._utils import git_stdout
from thinkweave.core.buffer import mirror_live_buffers
from thinkweave.core.config import Config
from thinkweave.core.fswrite import atomic_write_text, replace_between
from thinkweave.core.task_contract import TASK_ID_RE, TASK_KIND, validate_task_note
from thinkweave.core.vault import indexed_session_folders, parse_frontmatter

log = logging.getLogger(__name__)

# (base, ours, theirs) -> the combined task note. Raises ValueError with the
# reason when both sides changed one thing. The rules belong to the layer that
# writes task notes, so the caller passes them in.
MergeTask = Callable[[str, str, str], str]

BRANCH = "main"
REMOTE = "origin"
_REMOTE_REF = f"refs/remotes/{REMOTE}/{BRANCH}"
# Where a sync leaves work that it could not merge.
_CONFLICT_PREFIX = "conflict/"
# Named in full: a clone of one branch fetches only that one by itself.
_FETCH_MAIN = f"+refs/heads/{BRANCH}*:{_REMOTE_REF}*"
_FETCH_CONFLICTS = (
    f"+refs/heads/{_CONFLICT_PREFIX}*:refs/remotes/{REMOTE}/{_CONFLICT_PREFIX}*"
)

# Refs that stay on this machine. The commit its index has caught up with:
_INDEXED = "refs/weave/indexed"
# The remote's main as a sync last saw it. A fetch by hand does not move it.
_SEEN = "refs/weave/remote"
# The commit that the live files are being moved to, for as long as that takes.
_MOVING = "refs/weave/moving"
# What our own .git/index.lock holds. Git writes an index there, or nothing.
_OUR_LOCK = "weave moves the files of the vault\n"

# ``git merge-tree --write-tree`` arrived in this release.
MIN_GIT = (2, 38)
# GitHub refuses a push that holds a larger file.
MAX_FILE_BYTES = 100 * 1024 * 1024

# Seconds. The first commit of 17,000 notes on a Windows drive mount takes
# about ten minutes, so the local limit only ends a call that hangs. A stalled
# transfer ends sooner, through the low-speed limit in :func:`_run`.
LOCAL_TIMEOUT = 1800
NETWORK_TIMEOUT = 600
# A remote that does not answer at all: git itself waits minutes for one.
ANSWER_TIMEOUT = 20
# Two syncs that overlap on such a drive take up to 45 seconds each.
LOCK_WAIT = 120
# What a pull needs after its fetch, on 17,000 notes on a Windows drive mount.
APPLY_SECONDS = 1.6
APPLY_SECONDS_PER_FILE = 0.02

# How often a sync starts again when a file, or the remote, changes meanwhile.
MAX_ROUNDS = 5

_RULES_START = "# >>> thinkweave >>>"
_RULES_END = "# <<< thinkweave <<<"
# The ledger comes first: a user's own ``*.jsonl`` rule must not drop it. The
# folders after it win, so a copy inside one of them stays out.
_IGNORE = (
    "!events.jsonl",
    "!retrieval_log.jsonl",
    "!/verdicts.jsonl",
    "/.weave/",
    "/.obsidian/",
    "/.trash/",
    ".env",
)
_ATTRIBUTES = ("* -text", "*.jsonl merge=union", ".gitignore merge=union")
_MARKER_RE = re.compile(r"^(?:<{7}|\|{7}|={7}|>{7})(?= |$)", re.MULTILINE)


class VaultGitError(RuntimeError):
    """A git step on the vault failed; the message says what to do."""


class MergeConflict(VaultGitError):
    """Both sides changed ``files`` (path to reason, which can be empty) in
    ways that do not combine."""

    def __init__(self, files: dict[str, str], branch: str, refused: str, identity: list[str]):
        where = f"your work is on the branch {branch}"
        if refused:
            where = f"your work is only committed here: {refused}"
        super().__init__(
            f"{len(files)} file(s) changed here and on the remote in ways that do "
            f"not combine. {BRANCH} did not change, and {where}. To resolve: run "
            f"`git {' '.join(identity)} merge -X find-renames=100% {REMOTE}/{BRANCH}` in the "
            "vault, edit the files below, `git add` them, or `git rm` one that goes, then "
            "sync again."
            + "".join(
                f"\n  conflict: {path}" + (f" ({reason})" if reason else "")
                for path, reason in files.items()
            )
        )


@dataclass
class SetupResult:
    created: bool
    to_commit: int
    conversations: int
    tracked_but_ignored: list[str]
    too_large: list[str]


@dataclass
class SyncResult:
    committed: int = 0  # files committed here
    pulled: list[str] = field(default_factory=list)  # vault-relative paths
    pushed: bool = False
    remote: bool = False  # there is one to sync with
    nested: list[str] = field(default_factory=list)  # repositories inside, not saved


def is_git_vault(vault_root: Path) -> bool:
    """True iff the vault is the top level of its own repository. A vault
    inside some other repository is not one. Makes no git call."""
    return (vault_root / ".git").exists()


def commit(vault_root: Path) -> str:
    """The commit the vault is at; ``""`` for a vault without one, and for one
    that is not in git."""
    return git_stdout("rev-parse", "HEAD", cwd=str(vault_root)) if is_git_vault(vault_root) else ""


def setup(cfg: Config, generated: list[str], remote: str = "") -> SetupResult:
    """Make the vault a git repository, or bring an existing one up to date.

    ``generated`` holds the ignore patterns of files that weave regenerates.
    Writes the rules before anything is added, and commits nothing: the first
    :func:`sync` does.
    """
    _require_git()
    root = cfg.vault_root
    if not root.is_dir():
        raise VaultGitError(f"there is no vault at {root}")
    with _sync_lock(cfg):
        created = not is_git_vault(root)
        if created:
            _git(root, "init", "-q", "-b", BRANCH)
        _git(root, "config", "core.autocrlf", "false")
        _git(root, "config", "core.fileMode", "false")
        if remote:
            _set_remote(root, remote)
        _add_rules(root / ".gitattributes", _ATTRIBUTES)
        _add_rules(root / ".gitignore", [*_IGNORE, *generated, *_weave_dir_rule(cfg)])
        conversations = _ignore_conversations(
            root, _paths(root, "ls-files", "-co", "--exclude-standard")
        )
        to_commit, _ = _changed(root)
        return SetupResult(
            created=created,
            to_commit=len(to_commit),
            conversations=len(conversations),
            tracked_but_ignored=_paths(root, "ls-files", "-ci", "--exclude-standard"),
            too_large=_too_large(root, to_commit),
        )


def sync(cfg: Config, merge_task: MergeTask) -> SyncResult:
    """Commit, pull, merge, index and push the vault's ``main``.

    First each live session buffer is copied into its session folder, so a
    machine that goes away before the wrap does not take the ledger with it.
    Without a remote it only commits. Work that does not merge is pushed to a
    branch of its own, and ``main`` stays as it was. Raises :class:`VaultGitError` when a
    step fails; what was committed stays committed and goes out with the next
    sync.
    """
    root = cfg.vault_root
    if not is_git_vault(root):
        raise VaultGitError(
            f"the vault at {root} is not a git repository; run `weave sync setup` first"
        )
    _require_git()
    with _sync_lock(cfg):
        _undo_unfinished_move(root)
        try:
            mirror_live_buffers(cfg.weave_dir, indexed_session_folders(cfg))
        except OSError as exc:
            raise VaultGitError(f"the open sessions could not be saved: {exc}") from exc
        return _sync(cfg, merge_task)


def _sync(cfg: Config, merge_task: MergeTask) -> SyncResult:
    root = cfg.vault_root
    has_remote = _has_remote(root)
    result = SyncResult(remote=has_remote)
    refused = ""
    for _ in range(MAX_ROUNDS):
        committed, result.nested = _commit(root, has_remote, merge_task)
        result.committed += committed
        if not has_remote:
            return result
        ours = _rev(root, "HEAD")
        if ours:
            _begin_indexed(root, ours)
        theirs = _fetch(root)
        if ours and theirs and (broken := _broken_by_merge(root, ours, theirs)):
            raise VaultGitError(
                "a merge in the vault left these files broken. Nothing was pushed. "
                "Correct them, then sync again:\n  "
                + "\n  ".join(f"{path}: {reason}" for path, reason in broken.items())
            )
        if theirs and not (ours and _is_ancestor(root, theirs, ours)):
            behind = ours is None or _is_ancestor(root, ours, theirs)
            target = theirs if behind else _merge(root, ours, theirs, merge_task)
            refused = _advance(root, ours, target)
            if refused:
                continue
            result.pulled += _diff(root, ours or _EMPTY_TREE, target)
            ours = target
        _index_new(cfg)
        if ours == theirs:
            return result
        _check_unpushed_sizes(root)
        refused = _push(root, f"{BRANCH}:{BRANCH}")
        if not refused:
            result.pushed = True
            _git(root, "update-ref", _SEEN, BRANCH)
            _drop_merged_branches(root)
            return result
        if _fetch(root) == theirs:
            break
    raise VaultGitError(f"the sync did not finish; your changes are committed. {refused}")


def pull(cfg: Config, seconds: float) -> str:
    """Take in and index what the remote has new, for a session that waits.

    Only the plain case: nothing to merge, and few enough files for what is
    left of ``seconds``. That is settled before a file is touched. Else the vault stays as it is, the next sync
    does the work, and the reason is returned. It does not commit, and it never
    looks through the whole vault, which takes seconds on a slow drive.
    """
    root = cfg.vault_root
    end = time.monotonic() + seconds
    if not cfg.index_db.exists():
        return "this machine has no index yet"
    if seconds <= 0:
        return "no time is left for it"

    def fits(files: int) -> bool:
        return APPLY_SECONDS + files * APPLY_SECONDS_PER_FILE <= end - time.monotonic()

    with _sync_lock(cfg, wait=seconds):
        if (target := _rev(root, _MOVING)) and not fits(2 * len(_diff(root, "HEAD", target))):
            return "an earlier sync broke off, and there is no time to undo it"
        _undo_unfinished_move(root)
        if not _has_remote(root):
            return ""
        seen = _seen(root)
        _git(
            root, "fetch", "-q", "--no-tags", "--no-auto-maintenance", REMOTE, _FETCH_MAIN,
            network=True, limit=max(end - time.monotonic(), 0.1),
        )
        ours, theirs = _rev(root, "HEAD"), _take_remote(root, seen)
        if not (ours and theirs) or _is_ancestor(root, theirs, ours):
            return ""
        if _branch(root) != BRANCH or not _is_ancestor(root, ours, theirs):
            return "the vault has commits of its own to merge"
        _begin_indexed(root, ours)
        files = len(_diff(root, _INDEXED, theirs))
        if not fits(files):
            return f"{files} changed file(s) do not fit in the time that is left"
        if refused := _advance(root, ours, theirs):
            return refused
        # Another writer may hold the index for as long as it likes.
        _index_new(cfg, busy_timeout_ms=1000)
    return ""


# --- Steps of a sync ---

_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _commit(root: Path, has_remote: bool, merge_task: MergeTask) -> tuple[int, list[str]]:
    """Commit every change in the vault; the number of files committed, and the
    repositories inside the vault that git leaves out."""
    branch = _branch(root)
    if branch != BRANCH:
        raise VaultGitError(
            f"the vault is on {branch or 'no branch'}, and a sync works on {BRANCH}. Run "
            f"`git fetch {REMOTE} {BRANCH}:{BRANCH}` and `git switch {BRANCH}` in the vault, "
            "merge what the other branch holds, then sync again"
        )
    merging = _rev(root, "MERGE_HEAD") is not None
    if merging:
        _finish_merge(root, merge_task)
    changed, nested = _changed(root)
    if _ignore_conversations(root, changed):
        changed, nested = _changed(root)
    if has_remote and (large := _too_large(root, changed)):
        raise VaultGitError(
            "GitHub refuses files over 100 MB. Nothing was committed. Move these "
            "out of the vault, or add them to its .gitignore:\n  " + "\n  ".join(large)
        )
    if changed:
        _add(root, changed)  # exactly the files checked above
    if not merging and _run(root, "diff", "--cached", "--quiet").returncode == 0:
        return 0, nested
    _git(root, "commit", "-q", "-m", f"weave sync from {socket.gethostname()}")
    return len(changed), nested


def _fetch(root: Path) -> str | None:
    """The remote's ``main`` as it is now; None when it has none."""
    seen = _seen(root)
    try:
        _git(root, "ls-remote", REMOTE, BRANCH, network=True, limit=ANSWER_TIMEOUT)
        _git(
            root, "fetch", "-q", "--no-tags", "--prune", REMOTE, _FETCH_MAIN, _FETCH_CONFLICTS,
            network=True,
        )
    except VaultGitError as exc:
        raise VaultGitError(
            f"{exc}\nYour changes are committed and go out with the next sync."
        ) from exc
    return _take_remote(root, seen)


def _seen(root: Path) -> str | None:
    """The remote's ``main`` at the last sync, or as the clone brought it. Asked
    before a fetch, which moves git's own record of it."""
    if not _rev(root, _SEEN) and (cloned := _rev(root, _REMOTE_REF)):
        _git(root, "update-ref", _SEEN, cloned)
    return _rev(root, _SEEN)


def _take_remote(root: Path, seen: str | None) -> str | None:
    """The ``main`` that a fetch brought. Raises when it dropped commits that
    this vault still has: someone took them out, and a push would bring them
    back. ``_SEEN`` stays then, so that every later sync stops here too."""
    theirs, ours = _rev(root, _REMOTE_REF), _rev(root, "HEAD")
    if theirs is None or theirs == _rev(root, _SEEN):
        return theirs
    if seen and ours and not _is_ancestor(root, seen, theirs) and _is_ancestor(root, seen, ours):
        raise VaultGitError(
            f"the remote's {BRANCH} was rewritten: commits that this vault has are gone from "
            "it. Nothing was pushed, because that would bring back what was taken out. "
            "To go on: move the vault's folder away, clone the remote in its place, run "
            "`weave index`, and copy in what was only here. In the old folder, "
            f"`git diff --stat {_SEEN} {BRANCH}` lists that"
        )
    _git(root, "update-ref", _SEEN, theirs)
    return theirs


# --- Combining two sides ---

# What git calls a path's version: its mode and blob. Mode 0 is no file.
_Version = str


def _gone(version: _Version) -> bool:
    return version.startswith("000000 ")


def _changes(root: Path, old: str, new: str) -> dict[str, tuple[_Version, _Version]]:
    """Each path that differs between two commits, with both versions."""
    raw = _git(root, "diff", "--raw", "-z", "--no-renames", "--no-abbrev", old, new).split("\0")
    changes = {}
    for meta, path in zip(raw[::2], raw[1::2]):
        old_mode, new_mode, old_blob, new_blob, _ = meta[1:].split(" ")
        changes[path] = (f"{old_mode} {old_blob}", f"{new_mode} {new_blob}")
    return changes


@dataclass
class _Combined:
    base: str
    files: dict[str, _Version] = field(default_factory=dict)  # what changes since base
    conflicts: dict[str, str] = field(default_factory=dict)  # path to reason
    # Paths that belong to the outcome for another path.
    along: dict[str, list[str]] = field(default_factory=dict)


def _merge(root: Path, ours: str, theirs: str, merge_task: MergeTask) -> str:
    """The commit that combines both sides, built outside the working tree."""
    combined = _combine(root, ours, theirs, merge_task)
    conflicts = combined.conflicts
    if not conflicts:
        commit = _git(
            root, "commit-tree", _tree(root, combined.files, combined.base),
            "-p", ours, "-p", theirs, "-m", f"Merge {REMOTE}/{BRANCH}",
        ).strip()
        conflicts = _broken_by_merge(root, commit, theirs)
        if not conflicts:
            return commit
    options = [*_identity(root), "merge.directoryRenames=false"]
    raise MergeConflict(
        conflicts, *_push_aside(root, ours, theirs), [f"-c {option}" for option in options]
    )


def _combine(root: Path, ours: str, theirs: str, merge_task: MergeTask) -> _Combined:
    """The one place where two versions of a vault file meet.

    A path that one side changed comes from that side. Where both did,
    ``merge_task`` settles the task notes, ``.gitattributes`` the append-only
    files and git's three-way merge the rest. Git sees only those paths: it takes
    a note for a renamed one when the texts are alike, and would then put the
    edit of one note into another. Here a note that moved is known by its id.
    """
    base = _merge_base(root, ours, theirs)
    if not base:
        raise VaultGitError(
            f"this vault and the remote's {BRANCH} have no common history, so they do not "
            "merge. Nothing was pushed. Clone the remote into a new folder, and copy in "
            "the files that are only here"
        )
    mine, other = _changes(root, base, ours), _changes(root, base, theirs)
    done = _Combined(base)
    _make_room_for_sources(root, ours, theirs, mine, other, done.along)
    for path in _file_and_folder(mine, other):
        done.conflicts[path] = "a file on one side and a folder on the other"

    both: dict[str, tuple[_Version, _Version, _Version]] = {}
    for path in dict.fromkeys([*other, *mine]):
        old = (mine.get(path) or other[path])[0]
        a, b = (side[path][1] if path in side else old for side in (mine, other))
        if a == b or b == old:
            done.files[path] = a
        elif a == old:
            done.files[path] = b
        elif not (_gone(a) or _gone(b)):
            both[path] = (old, a, b)
        else:
            side, commit = (mine, ours) if _gone(a) else (other, theirs)
            moved = _moved_to(root, path, old, side, commit)
            if not moved or moved in (other if side is mine else mine):
                done.conflicts[path] = "changed on one side and removed on the other"
                continue
            done.files[path] = side[path][1]
            done.along[path] = [moved]
            there = side[moved][1]
            both[moved] = (old, there, b) if side is mine else (old, a, there)

    for path in filter(_is_task, list(both)):
        texts = [_text(root, version) for version in both.pop(path)]
        try:
            done.files[path] = _blob(root, merge_task(*texts))
        except ValueError as exc:
            done.conflicts[path] = str(exc)
    if both:
        # The three sides with nothing but these paths in them.
        sides: list[str] = []
        for n in range(3):
            tree = _tree(root, {path: versions[n] for path, versions in both.items()})
            parent = ["-p", sides[0]] if sides else []
            sides.append(_git(root, "commit-tree", tree, *parent, "-m", "one side").strip())
        merged = _run(
            root, "merge-tree", "--write-tree", "-z", "--name-only", "--no-messages",
            *sides[1:], ok=(0, 1),
        )
        tree, *names = merged.stdout.rstrip("\0").split("\0")
        for entry in filter(None, _git(root, "ls-tree", "-r", "-z", tree).split("\0")):
            meta, path = entry.split("\t", 1)
            mode, _, blob = meta.split(" ")
            done.files[path] = f"{mode} {blob}"
        done.conflicts.update(dict.fromkeys(names, ""))
    return done


def _merge_base(root: Path, ours: str, theirs: str) -> str:
    return _run(root, "merge-base", ours, theirs, ok=(0, 1)).stdout.strip()


def _file_and_folder(mine: dict, other: dict) -> set[str]:
    """Paths that are a file on one side and a folder on the other."""
    files = [{path for path, (_, new) in side.items() if not _gone(new)} for side in (mine, other)]
    folders = [{str(up) for path in side for up in PurePosixPath(path).parents} for side in files]
    return (files[0] & folders[1]) | (files[1] & folders[0])


def _moved_to(root: Path, path: str, old: _Version, side: dict, commit: str) -> str:
    """Where ``side`` moved the file that it removed at ``path``; ``""`` when it did
    not. A note keeps its id. Any other file must be the same, name and text."""
    added = {new_path: new for new_path, (was, new) in side.items() if _gone(was)}
    note_id = _note(_text(root, old)).get("id") if path.endswith(".md") else None
    if note_id:
        found = [
            name for name in _holding(root, str(note_id), commit)
            if name in added and _note(_text(root, added[name])).get("id") == note_id
        ]
    else:
        name = PurePosixPath(path).name
        found = [p for p, new in added.items() if new == old and PurePosixPath(p).name == name]
        if not _text(root, old):
            found = []  # empty files are all the same
    return found[0] if len(found) == 1 else ""


def _make_room_for_sources(
    root: Path, ours: str, theirs: str, mine: dict, other: dict, along: dict[str, list[str]]
) -> None:
    """Two sides can each add a source under one title, and so at one path. They
    are two notes: the remote's stays, and ours moves to a free name in ``mine``,
    with the files beside it. The links that our notes hold follow it."""
    for path in sorted(mine.keys() & other.keys()):
        if not path.endswith(".md") or path not in mine:
            continue
        (old, a), (_, b) = mine[path], other[path]
        if not _gone(old) or a == b:
            continue
        notes = [_note(_text(root, version)) for version in (a, b)]
        if any(n.get("type") != "source" for n in notes) or notes[0].get("id") == notes[1].get("id"):
            continue
        # A folder of its own, or one flat file.
        folder = path.endswith("/source.md")
        stem, end = path.removesuffix("/source.md" if folder else ".md"), "/" if folder else ".md"
        n = 1
        while any(
            _git(root, "ls-tree", commit, "--", f"{stem}-{n}{end}".rstrip("/"))
            for commit in (ours, theirs)
        ):
            n += 1
        moving = [
            p for p, (was, new) in mine.items()
            if (p.startswith(stem + end) if folder else p == path) and _gone(was) and not _gone(new)
        ]
        link = re.compile(re.escape(f"[[{stem}") + (r"(?=/)" if folder else r"(?=\.md|[\]|#])"))
        naming = [p for p in _holding(root, f"[[{stem}", ours) if p in mine]
        for p in naming:
            text = link.sub(lambda _: f"[[{stem}-{n}", _text(root, mine[p][1]))
            mine[p] = (mine[p][0], _blob(root, text))
        for p in moving:
            mine[f"{stem}-{n}{p.removeprefix(stem)}"] = mine.pop(p)
        along[path] = [*moving, *(f"{stem}-{n}{p.removeprefix(stem)}" for p in moving), *naming]


def _holding(root: Path, words: str, commit: str) -> list[str]:
    """The notes in ``commit`` that hold ``words``."""
    found = _run(root, "grep", "-l", "-z", "-F", "-e", words, commit, "--", "*.md", ok=(0, 1))
    return [name.partition(":")[2] for name in found.stdout.split("\0") if name]


def _note(text: str) -> dict:
    return parse_frontmatter(text)[0]


def _is_task(path: str) -> bool:
    name = PurePosixPath(path)
    return name.suffix == ".md" and TASK_ID_RE.fullmatch(name.stem) is not None


def _finish_merge(root: Path, merge_task: MergeTask) -> None:
    """In a merge that someone started by hand, settle what a sync settles by
    itself and git left open, and task notes that were added with conflict
    markers. What does not combine stays as it is."""
    theirs = _rev(root, "MERGE_HEAD")
    if not _merge_base(root, "HEAD", theirs):
        return
    combined = _combine(root, "HEAD", theirs, merge_task)
    left = set(_paths(root, "diff", "--name-only", "--diff-filter=U"))
    for path in filter(_is_task, combined.files):
        live = root / path
        if live.exists() and _MARKER_RE.search(live.read_text(encoding="utf-8")):
            left.add(path)
    settled: dict[str, _Version] = {}
    for path in left - combined.conflicts.keys():
        for name in (path, *combined.along.get(path, [])):
            if name not in combined.conflicts:
                settled[name] = combined.files.get(name, _NO_FILE)
    if not settled:
        return
    _set_entries(root, settled)
    for path in settled:
        if _gone(settled[path]):
            _remove(root, path)
    present = [path for path, version in settled.items() if not _gone(version)]
    _git(root, "checkout-index", "-f", "-q", "-z", "--stdin", stdin=_nul(present))


_NO_FILE: _Version = f"000000 {'0' * 40}"


def _tree(root: Path, files: dict[str, _Version], base: str = "") -> str:
    """The tree of ``base``, or an empty one, with ``files`` put into it."""
    with tempfile.TemporaryDirectory() as folder:
        index = str(Path(folder, "index"))
        _git(root, "read-tree", base or "--empty", index=index)
        _set_entries(root, files, index=index)
        return _git(root, "write-tree", index=index).strip()


def _set_entries(root: Path, files: dict[str, _Version], **kwargs) -> None:
    # Removals first: a folder can take the place of a file.
    lines = sorted(f"{version}\t{path}" for path, version in files.items())
    _git(root, "update-index", "-z", "--index-info", stdin=_nul(lines), **kwargs)


def _blob(root: Path, text: str) -> _Version:
    return f"100644 {_git(root, 'hash-object', '-w', '--stdin', stdin=text).strip()}"


def _text(root: Path, version: _Version) -> str:
    return "" if _gone(version) else _git(root, "cat-file", "blob", version.split(" ")[1])


def _nul(items: list[str]) -> str:
    return "".join(f"{item}\0" for item in items)


def _broken_by_merge(root: Path, tip: str, theirs: str) -> dict[str, str]:
    """Path to reason for each file that a merge not on the remote yet
    combined, and that does not read at ``tip``. A defect that one side
    already had is not the merge's, and never blocks a sync."""
    broken: dict[str, str] = {}
    for merge in _git(root, "rev-list", "--merges", tip, "--not", theirs).split():
        # -c: only the files that differ from both parents.
        for path in _paths(
            root, "diff-tree", "-r", "-c", "--name-only", "--no-commit-id", merge
        ):
            text = _show(root, tip, path)
            if text is None:
                continue
            sides = [_show(root, f"{merge}^{n}", path) or "" for n in (1, 2)]
            if not any(sides):
                continue  # a note that the merge moved
            markers = set(_MARKER_RE.findall(text))
            if any(markers - set(_MARKER_RE.findall(side)) for side in sides):
                broken[path] = "it holds a conflict marker"
            elif path.endswith(".md") and (defect := _defect(text)):
                if not any(map(_defect, sides)):
                    broken[path] = defect
    return broken


def _defect(text: str) -> str:
    """Why a note's frontmatter does not read, or ``""``. The vault's own
    parser accepts almost anything, so this one is strict."""
    if not text.startswith("---\n"):
        return ""
    block, end, _ = text[4:].partition("\n---")
    if not end:
        return "its frontmatter has no end"
    try:
        fields = yaml.compose(block, Loader=yaml.SafeLoader)
    except yaml.YAMLError as exc:
        return "its frontmatter is not valid YAML: " + " ".join(str(exc).split())
    if not isinstance(fields, yaml.MappingNode):
        return "its frontmatter is not a list of fields"
    names = [name.value for name, _ in fields.value]
    if twice := {name for name in names if names.count(name) > 1}:
        return f"its frontmatter sets {', '.join(sorted(twice))} twice"
    fm, _ = parse_frontmatter(text)
    return "; ".join(validate_task_note(fm)) if fm.get("kind") == TASK_KIND else ""


def _push_aside(root: Path, ours: str, theirs: str) -> tuple[str, str]:
    """Push this machine's work to a branch of its own: the branch, and what
    git said when that failed. The name comes from the first commit that is
    not on ``main``, so the next try moves the same branch forward."""
    first = _git(root, "rev-list", "--reverse", "--first-parent", ours, "--not", theirs)
    host = re.sub(r"[^A-Za-z0-9]+", "-", socket.gethostname())
    branch = f"{_CONFLICT_PREFIX}{host}-{first[:12]}"
    return branch, _push(root, f"{ours}:refs/heads/{branch}")


def _drop_merged_branches(root: Path) -> None:
    """Remove the conflict branches whose work is on ``main`` now. The lease
    keeps one that another machine moved meanwhile."""
    merged = _git(
        root, "for-each-ref", f"--merged={BRANCH}", "--format=%(objectname) %(refname:lstrip=3)",
        f"refs/remotes/{REMOTE}/{_CONFLICT_PREFIX}",
    )
    for line in merged.splitlines():
        tip, branch = line.split(" ", 1)
        _run(
            root, "push", "-q", f"--force-with-lease=refs/heads/{branch}:{tip}",
            REMOTE, f":refs/heads/{branch}", network=True,
        )


def _begin_indexed(root: Path, ours: str) -> None:
    """In a clone that never synced, take its index to stand at ``ours``."""
    if not _rev(root, _INDEXED):
        _git(root, "update-ref", _INDEXED, ours)


def _index_new(cfg: Config, **options) -> None:
    """Index what changed since the last sync that indexed: what this one
    pulled, and what came in through a merge by hand or a sync that broke off.
    A failure never holds back the push; the next sync tries again."""
    root = cfg.vault_root
    paths = _diff(root, _rev(root, _INDEXED) or _EMPTY_TREE, "HEAD")
    if not paths:
        return
    from thinkweave.core.indexer import Indexer

    indexer = Indexer(cfg, **options)
    try:
        if cfg.index_db.exists():
            indexer.index_paths(paths)
        else:
            indexer.rebuild()
    except Exception:
        log.warning("the vault is not fully indexed; the next sync tries again", exc_info=True)
        return
    finally:
        indexer.close()
    _git(root, "update-ref", _INDEXED, "HEAD")


def _advance(root: Path, ours: str | None, target: str) -> str:
    """Move ``main`` and the live files from ``ours`` to ``target``; why not, when a
    file that it would replace changed meanwhile. Then nothing has changed.

    Each file is replaced in one step, by this process, so a death leaves every
    file old or new and never cut off. ``_MOVING`` and our own lock on git's index
    tell the next sync about it: see :func:`_undo_unfinished_move`.
    """
    git_dir = _git_dir(root)
    stage, lock = git_dir / "weave-move", git_dir / "index.lock"
    index = str(stage / "index")
    changes = _changes(root, ours or _EMPTY_TREE, target)
    before = {path: _stamp(root / path) for path in changes}

    def still(path: str) -> Path:
        if _stamp(root / path) != before[path]:
            raise VaultGitError(f"{path} changed during the sync")
        return root / path

    _git(root, "update-ref", _MOVING, target)
    try:
        with open(lock, "x", encoding="utf-8") as mark:
            mark.write(_OUR_LOCK)
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir()
        if (git_dir / "index").exists():
            shutil.copy2(git_dir / "index", index)  # with its time: git compares by it
        step = ("read-tree", "-m", ours or _EMPTY_TREE, target)
        _git(root, *step, "-u", "-n", index=index)  # refuses, and does nothing else
        _git(root, *step, "-i", index=index)
        present = [path for path, (_, new) in changes.items() if not _gone(new)]
        _export(root, stage / "new", present, index)
        for path, (_, new) in changes.items():
            if _gone(new):
                still(path)
                _remove(root, path)
        for path in present:
            live = still(path)
            live.parent.mkdir(parents=True, exist_ok=True)
            os.replace(stage / "new" / path, live)
        _add(root, present, index=index)
        _git(root, "update-ref", f"refs/heads/{BRANCH}", target, ours or "")
        os.replace(index, git_dir / "index")
        lock.unlink()
        _forget_move(root, stage)
        return ""
    except (OSError, VaultGitError) as exc:
        _undo_unfinished_move(root)
        return str(exc)


def _undo_unfinished_move(root: Path) -> None:
    """Put back what a move of the live files changed before it died.

    A file goes back only while it is exactly the version it was moved to. Any
    other text is someone's edit since then: it stays, and the sync commits and
    merges it. A second death leaves a state that this can start from again.
    """
    target = _rev(root, _MOVING)
    if not target:
        return
    git_dir, head = _git_dir(root), _rev(root, "HEAD")
    stage, lock = git_dir / "weave-move", git_dir / "index.lock"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir()
    changes = _changes(root, head or _EMPTY_TREE, target)
    for n, commit in enumerate((head or _EMPTY_TREE, target)):
        index = str(stage / f"index-{n}")
        _git(root, "read-tree", commit, index=index)
        present = [path for path, versions in changes.items() if not _gone(versions[n])]
        _export(root, stage / str(n), present, index)
    undo = [
        path for path in changes
        if _same(root / path, stage / "1" / path) and not _same(root / path, stage / "0" / path)
    ]
    back = [path for path in undo if not _gone(changes[path][0])]
    for path in set(undo) - set(back):
        _remove(root, path)
    for path in back:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        os.replace(stage / "0" / path, root / path)
    # The sync lock is ours, so the process that wrote this mark is dead.
    if lock.exists() and lock.read_bytes() == _OUR_LOCK.encode():
        lock.unlink()
    if head == target:
        _git(root, "read-tree", "-m", "-i", target)  # it died before its last step
    _add(root, back)
    _forget_move(root, stage)


def _forget_move(root: Path, stage: Path) -> None:
    _git(root, "update-ref", "-d", _MOVING)
    shutil.rmtree(stage, ignore_errors=True)


def _export(root: Path, folder: Path, paths: list[str], index: str) -> None:
    """Write ``paths`` as they are in ``index`` to a folder beside the vault's."""
    _git(
        root, "checkout-index", "-f", "-q", "-z", "--stdin", f"--prefix={folder}/",
        stdin=_nul(paths), index=index,
    )


def _add(root: Path, paths: list[str], **kwargs) -> None:
    """Take exactly these live files into git's index, with no scan of the vault."""
    _git(
        root, "update-index", "--add", "--remove", "--replace", "-z", "--stdin",
        stdin=_nul(paths), **kwargs,
    )


def _remove(root: Path, path: str) -> None:
    """Remove a live file, and the folders that are empty then."""
    (root / path).unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        for folder in PurePosixPath(path).parents[:-1]:
            (root / folder).rmdir()


def _same(live: Path, copy: Path) -> bool:
    """Whether two files hold the same, or both are missing."""
    if live.is_symlink() or copy.is_symlink():
        return live.is_symlink() and copy.is_symlink() and os.readlink(live) == os.readlink(copy)
    if live.is_file() and copy.is_file():
        return filecmp.cmp(live, copy, shallow=False)
    return not live.exists() and not copy.exists()


def _stamp(path: Path) -> tuple[int, ...] | None:
    try:
        found = os.lstat(path)
    except OSError:
        return None
    return found.st_mtime_ns, found.st_size, found.st_ino


def _git_dir(root: Path) -> Path:
    return Path(_git(root, "rev-parse", "--absolute-git-dir").strip())


def _push(root: Path, refspec: str) -> str:
    """Push ``refspec``; what git said when that failed, else ``""``."""
    pushed = _run(root, "push", "-q", REMOTE, refspec, network=True)
    return "" if pushed.returncode == 0 else pushed.stderr.strip() or "git push failed"


def _check_unpushed_sizes(root: Path) -> None:
    """A file that a later commit removed still blocks the push."""
    objects = _git(root, "rev-list", "--objects", BRANCH, "--not", f"--remotes={REMOTE}")
    sizes = _git(
        root, "cat-file", "--batch-check=%(objecttype) %(objectsize) %(rest)", stdin=objects
    )
    large = []
    for line in sizes.splitlines():
        kind, size, path = line.split(" ", 2)
        if kind == "blob" and int(size) > MAX_FILE_BYTES:
            large.append(_sized(path, int(size)))
    if large:
        raise VaultGitError(
            "GitHub refuses files over 100 MB, and commits that are not pushed yet "
            "hold these. Nothing was pushed. Remove them from those commits:\n  "
            + "\n  ".join(large)
        )


# --- Files and rules ---


def _changed(root: Path) -> tuple[list[str], list[str]]:
    """Vault-relative paths of every change git would commit, and of the
    repositories inside the vault, whose files it does not see."""
    out = _git(root, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")
    entries = [e for e in out.split("\0") if e]
    unmerged = [e[3:] for e in entries if "U" in e[:2] or e[:2] in ("AA", "DD")]
    if unmerged:
        raise VaultGitError(
            "a merge in the vault is not finished. Resolve these files and "
            "`git add` them, then sync again:\n  " + "\n  ".join(unmerged)
        )
    paths = [e[3:] for e in entries]
    return [p for p in paths if not p.endswith("/")], [p for p in paths if p.endswith("/")]


def _too_large(root: Path, paths: list[str]) -> list[str]:
    large = []
    for path in paths:
        with contextlib.suppress(OSError):  # deleted, or gone since the scan
            size = (root / path).stat().st_size
            if size > MAX_FILE_BYTES:
                large.append(_sized(path, size))
    return large


def _sized(path: str, size: int) -> str:
    return f"{path} ({size / 1024 / 1024:.0f} MB)"


def _weave_dir_rule(cfg: Config) -> list[str]:
    weave_dir, root = cfg.weave_dir.resolve(), cfg.vault_root.resolve()
    if weave_dir == root or not weave_dir.is_relative_to(root):
        return []
    return [f"/{_escape(weave_dir.relative_to(root).as_posix())}/"]


def _ignore_conversations(root: Path, paths: list[str]) -> list[str]:
    """Add an ignore rule for each imported ChatGPT conversation in ``paths``.
    They are known by their frontmatter: the importers file them in more than
    one folder."""
    found = [p for p in paths if p.endswith(".md") and _is_conversation(root / p)]
    if found:
        _add_rules(root / ".gitignore", [f"/{_escape(p)}" for p in found])
    return found


def _is_conversation(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if "chatgpt" not in text:
        return False
    fm, _ = parse_frontmatter(text)
    return (
        "chatgpt_id" in fm
        or fm.get("imported_from") == "chatgpt"
        or fm.get("source_type") == "chatgpt"
    )


def _escape(path: str) -> str:
    return re.sub(r"([\\*?\[]| $)", r"\\\1", path)


def _add_rules(path: Path, rules: list[str] | tuple[str, ...]) -> None:
    """Add ``rules`` to our block in ``path``. Rules are only ever added, so
    machines with different settings do not undo each other's."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    block = text.partition(_RULES_START)[2].partition(_RULES_END)[0]
    merged = dict.fromkeys([*block.strip().splitlines(), *rules])
    new = replace_between(
        text, _RULES_START, _RULES_END,
        "\n".join([_RULES_START, *merged, _RULES_END]), on_missing="append",
    )
    if new != text:
        atomic_write_text(path, new.lstrip("\n"))


# --- The lock ---


@contextlib.contextmanager
def _sync_lock(cfg: Config, wait: float = LOCK_WAIT) -> Iterator[None]:
    """One sync at a time on a machine. A SQLite lock waits, works on every
    platform, and goes away with a process that dies."""
    cfg.weave_dir.mkdir(parents=True, exist_ok=True)
    lock = sqlite3.connect(
        cfg.weave_dir / "sync-lock.db", timeout=wait, isolation_level=None
    )
    try:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            raise VaultGitError(
                f"another sync of this vault did not finish within {wait:.0f} s ({exc})"
            ) from exc
        yield
    finally:
        lock.close()


# --- Git calls ---


def _require_git() -> None:
    needed = ".".join(map(str, MIN_GIT))
    try:
        found = subprocess.run(
            ["git", "--version"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise VaultGitError(f"git {needed} or later is needed, and git did not run") from exc
    version = re.search(r"(\d+)\.(\d+)", found)
    if version is None or tuple(map(int, version.groups())) < MIN_GIT:
        raise VaultGitError(f"git {needed} or later is needed; this machine has {found!r}")


def _set_remote(root: Path, url: str) -> None:
    current = _run(root, "remote", "get-url", REMOTE)
    if current.returncode:
        _git(root, "remote", "add", REMOTE, url)
    elif current.stdout.strip() != url:
        raise VaultGitError(
            f"the vault already has the remote {current.stdout.strip()}; change it "
            f"with `git remote set-url {REMOTE} <url>`"
        )


def _has_remote(root: Path) -> bool:
    return REMOTE in _git(root, "remote").split()


def _branch(root: Path) -> str:
    """The branch the vault is on; ``""`` for none."""
    return _run(root, "symbolic-ref", "-q", "--short", "HEAD").stdout.strip()


def _rev(root: Path, name: str) -> str | None:
    return _run(root, "rev-parse", "-q", "--verify", name).stdout.strip() or None


def _is_ancestor(root: Path, older: str, newer: str) -> bool:
    return _run(root, "merge-base", "--is-ancestor", older, newer, ok=(0, 1)).returncode == 0


def _diff(root: Path, old: str, new: str) -> list[str]:
    return _paths(root, "diff", "--name-only", "--no-renames", old, new)


def _show(root: Path, commit: str, path: str) -> str | None:
    """A file's text in ``commit``; None when it is not there."""
    found = _run(root, "cat-file", "blob", f"{commit}:{path}")
    return found.stdout if found.returncode == 0 else None


def _paths(root: Path, *args: str) -> list[str]:
    return [p for p in _git(root, args[0], "-z", *args[1:]).split("\0") if p]


def _git(root: Path, *args: str, **kwargs) -> str:
    """Stdout of a git call that must succeed."""
    return _run(root, *args, ok=(0,), **kwargs).stdout


def _run(
    root: Path,
    *args: str,
    ok: tuple[int, ...] = (),
    stdin: str = "",
    network: bool = False,
    index: str = "",
    limit: float = 0,
) -> subprocess.CompletedProcess[str]:
    """One git call on the vault with nobody there to answer a question.

    It never prompts, signs or runs a user's hooks, always has an identity,
    and ends at a time limit. An exit code outside ``ok`` raises; an empty
    ``ok`` leaves the code to the caller.
    """
    # Inherited GIT_DIR / GIT_INDEX_FILE (a git hook's) would aim elsewhere.
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX")
    }
    env |= {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "GCM_INTERACTIVE": "never",
        # A broken .git must fail here, not fall through to a repo around it.
        "GIT_CEILING_DIRECTORIES": str(root.resolve().parent),
    }
    if index:
        env["GIT_INDEX_FILE"] = index
    options = ["commit.gpgSign=false", f"core.hooksPath={os.devnull}"]
    if network:
        ssh = env.get("GIT_SSH_COMMAND") or _config(root, "core.sshCommand", env) or "ssh"
        env["GIT_SSH_COMMAND"] = f"{ssh} -o BatchMode=yes -o ConnectTimeout=15"
        options += ["http.lowSpeedLimit=1", "http.lowSpeedTime=30"]
    if args[0] in ("commit", "commit-tree", "merge"):
        options += _identity(root, env)
    command = ["git", *(part for o in options for part in ("-c", o)), *args]
    limit = limit or (NETWORK_TIMEOUT if network else LOCAL_TIMEOUT)
    with subprocess.Popen(
        command, cwd=root, env=env, start_new_session=network,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        try:
            out, err = process.communicate(os.fsencode(stdin), timeout=limit)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            # Terminate, not kill: git then removes its own index.lock. The
            # helpers of a transfer outlive git, so they are in one group.
            if network and os.name == "posix":
                os.killpg(process.pid, signal.SIGTERM)
            else:
                process.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(5)
            process.kill()
            if isinstance(exc, KeyboardInterrupt):
                raise
            raise VaultGitError(f"`git {args[0]}` did not finish within {limit:.0f} s") from None
    done = subprocess.CompletedProcess(
        command, process.returncode, os.fsdecode(out), err.decode("utf-8", "replace")
    )
    if ok and done.returncode not in ok:
        raise VaultGitError(f"`git {args[0]}` failed: {done.stderr.strip()}")
    return done


def _identity(root: Path, env: dict[str, str] | None = None) -> list[str]:
    """The settings that name a committer where the machine names none."""
    fallback = {"user.name": "thinkweave", "user.email": "thinkweave@localhost"}
    return [f"{key}={value}" for key, value in fallback.items() if not _config(root, key, env)]


def _config(root: Path, key: str, env: dict[str, str] | None) -> str:
    return subprocess.run(
        ["git", "config", "--get", key], cwd=root, env=env, capture_output=True, text=True
    ).stdout.strip()
