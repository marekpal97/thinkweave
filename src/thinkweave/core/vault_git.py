"""The vault as a git repository: setup, sync, ignore rules and the sync lock.

Every git call on the vault lives here. A vault that is not the top level of
its own repository is not a git vault: nothing here runs on it, and it works
as it always did.

A sync never leaves a merge in the live files. It commits what changed,
fetches, merges outside the working tree, checks the result, and only then lets
git move the live files to it. A move that dies halfway is undone by the next
sync or pull. The index follows before the push.
"""

from __future__ import annotations

import contextlib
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
from collections.abc import Callable, Iterable, Iterator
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
# The commits that the live files move from and to, for as long as that takes.
_FROM, _TO = "refs/weave/moving/from", "refs/weave/moving/to"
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
# What a pull needs after its fetch, on 17,000 notes on a Windows drive mount:
# the slowest runs with 3, 30 and 100 edited notes took 3.6, 4.7 and 5.7.
APPLY_SECONDS = 3.5
APPLY_SECONDS_PER_FILE = 0.04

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
_ATTRIBUTES = (
    "* -text",
    # A program on Windows can write a note with other line ends. Stored that
    # way, every line would differ from the other machines' version.
    *(f"*.{kind} text=auto eol=lf" for kind in ("md", "jsonl", "yaml")),
    "*.jsonl merge=union",
    ".gitignore merge=union",
)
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
            f"`{' -c '.join(['git', *identity])} merge -X find-renames=100% {REMOTE}/{BRANCH}` in the "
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
        try:
            _undo_unfinished_move(root)
            mirror_live_buffers(cfg.weave_dir, indexed_session_folders(cfg))
            return _sync(cfg, merge_task)
        except OSError as exc:
            raise VaultGitError(f"a file of the vault cannot be read or written: {exc}") from exc


def _sync(cfg: Config, merge_task: MergeTask) -> SyncResult:
    root = cfg.vault_root
    has_remote = _has_remote(root)
    result = SyncResult(remote=has_remote)
    refused = ""
    for _ in range(MAX_ROUNDS):
        _begin_indexed(root)  # before the commit, so that it is indexed too
        committed, result.nested = _commit(root, has_remote, merge_task)
        result.committed += committed
        if not has_remote:
            return result
        _begin_indexed(root)
        ours = _rev(root, "HEAD")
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
        # The commit, not the branch: someone can commit during the push.
        _check_unpushed_sizes(root, ours)
        refused = _push(root, f"{ours}:refs/heads/{BRANCH}")
        if not refused:
            result.pushed = True
            _git(root, "update-ref", _SEEN, ours)
            _drop_merged_branches(root, ours)
            return result
        if _fetch(root) == theirs:
            break
    raise VaultGitError(f"the sync did not finish; your changes are committed. {refused}")


def pull(cfg: Config, seconds: float) -> str:
    """Take in and index what the remote has new, for a session that waits.

    Only the plain case: nothing to merge, and few enough files for what is
    left of ``seconds``. That is settled before a file is touched. Else the vault
    stays as it is, the next sync does the work, and the reason is returned. It
    does not commit, and it never looks through the whole vault, which takes
    seconds on a slow drive.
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
        if _rev(root, _TO) and not fits(len(_diff(root, _FROM, _TO))):
            return "an earlier sync broke off, and there is no time to undo it"
        _undo_unfinished_move(root)
        if not _has_remote(root):
            return ""
        _git(
            root, "fetch", "-q", "--no-tags", "--no-auto-maintenance", REMOTE, _FETCH_MAIN,
            network=True, limit=max(end - time.monotonic(), 0.1),
        )
        ours, theirs = _rev(root, "HEAD"), _take_remote(root)
        if not (ours and theirs) or _is_ancestor(root, theirs, ours):
            return ""
        if _branch(root) != BRANCH or not _is_ancestor(root, ours, theirs):
            return "the vault has commits of its own to merge"
        _begin_indexed(root)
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
        _settle_tasks(root, merge_task)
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
    return _take_remote(root)


def _take_remote(root: Path) -> str | None:
    """The ``main`` that a fetch brought. Raises when the remote once had commits
    that are gone from it and still here: someone took them out, and a push would
    bring them back. ``_SEEN`` stays then, so that every later sync stops too."""
    theirs, ours = _rev(root, _REMOTE_REF), _rev(root, "HEAD")
    if theirs and ours and not _is_ancestor(root, ours, theirs):
        # At the last sync, and by git's own log, which knows of the clone, and of
        # a pull or push by hand. A line there starts with the old and new commit.
        seen, moves = _rev(root, _SEEN), _git_dir(root) / "logs" / _REMOTE_REF
        lines = moves.read_text("utf-8", "replace").splitlines() if moves.exists() else []
        commits = {seen, *(commit for line in lines for commit in line.split()[:2])}
        had = [f"^{commit}" for commit in commits if commit and commit.strip("0")]
        only_here = _git(root, "rev-list", ours, f"^{theirs}").split()
        never_there = _git(
            root, "rev-list", "--ignore-missing", "--stdin",
            stdin="\n".join([ours, f"^{theirs}", *had, ""]),
        ).split()
        if gone := [commit for commit in only_here if commit not in set(never_there)]:
            raise VaultGitError(
                f"the remote's {BRANCH} was rewritten: commits that this vault has are gone from "
                "it. Nothing was pushed, because that would bring back what was taken out. "
                "To go on: move the vault's folder away, clone the remote in its place, run "
                "`weave index`, and copy in what was only here. In the old folder, "
                f"`git diff --stat {gone[0][:12]} {BRANCH}` lists that"
            )
    if theirs:
        _git(root, "update-ref", _SEEN, theirs)
    return theirs


# --- Combining two sides ---

# What git calls a path's version: its mode and blob. Mode 0 is no file.
_Version = str


def _gone(version: _Version) -> bool:
    return version.startswith("000000 ")


def _changes(root: Path, old: str, new: str) -> dict[str, tuple[_Version, _Version]]:
    """Each file that differs between two commits, with both versions."""
    raw = _git(root, "diff", "--raw", "-z", "--no-renames", "--no-abbrev", old, new).split("\0")
    changes = {}
    for meta, path in zip(raw[::2], raw[1::2]):
        old_mode, new_mode, old_blob, new_blob, _ = meta[1:].split(" ")
        if "160000" not in (old_mode, new_mode):  # a repository inside, not a file
            changes[path] = (f"{old_mode} {old_blob}", f"{new_mode} {new_blob}")
    return changes


def _merge(root: Path, ours: str, theirs: str, merge_task: MergeTask) -> str:
    """The commit that combines both sides, built outside the working tree."""
    with tempfile.TemporaryDirectory() as folder:
        tree, conflicts = _combine(root, ours, theirs, merge_task, folder)
    if not conflicts:
        commit = _git(
            root, "commit-tree", tree, "-p", ours, "-p", theirs, "-m", f"Merge {REMOTE}/{BRANCH}",
        ).strip()
        conflicts = _broken_by_merge(root, commit, theirs)
        if not conflicts:
            return commit
    options = [*_identity(root), "merge.directoryRenames=false"]
    raise MergeConflict(conflicts, *_push_aside(root, ours, theirs), options)


def _combine(
    root: Path, ours: str, theirs: str, merge_task: MergeTask, folder: str
) -> tuple[str, dict[str, str]]:
    """The one place where two versions of a vault file meet: the combined tree,
    and path to reason for what does not combine.

    ``git read-tree`` takes what one side changed. It never looks for renames:
    ``git merge`` takes a note for a renamed one when the texts are alike, and
    would then put the edit of one note into another. Of the paths that both
    sides hold, ``merge_task`` settles the task notes, and git's content merge
    the rest, with ``.gitattributes`` for the append-only files.
    """
    bases = _run(root, "merge-base", "--all", ours, theirs, ok=(0, 1)).stdout.split()
    if not bases:
        raise VaultGitError(
            f"this vault and the remote's {BRANCH} have no common history, so they do not "
            "merge. Nothing was pushed. Clone the remote into a new folder, and copy in "
            "the files that are only here"
        )

    def three_way(mine: str) -> tuple[str, dict[str, dict[int, _Version]]]:
        """An index with both sides in it, and what git left open there: each
        path's versions, by git's number for the base (1), ours (2), theirs (3)."""
        index = str(Path(folder, mine))
        _git(root, "read-tree", "-i", "-m", "--aggressive", *bases, mine, theirs, index=index)
        left: dict[str, dict[int, _Version]] = {}
        for entry in filter(None, _git(root, "ls-files", "-u", "-z", index=index).split("\0")):
            meta, path = entry.split("\t", 1)
            version, _, side = meta.rpartition(" ")
            left.setdefault(path, {})[int(side)] = version
        return index, left

    mine, (index, left) = ours, three_way(ours)
    if room := _make_room_for_sources(root, bases[0], ours, theirs, left):
        mine, (index, left) = room, three_way(room)
    conflicts = _in_two_places(root, bases[0], mine, theirs)
    files: dict[str, _Version] = {}
    both: dict[str, dict[int, _Version]] = {}
    for path, sides in left.items():
        if not {2, 3} <= sides.keys():
            conflicts[path] = (
                "changed on one side and removed on the other" if 1 in sides
                else "a file on one side and a folder on the other"
            )
        elif path.endswith(".md") and len(_by_id(root, sides).keys() - {""}) > 1:
            conflicts[path] = "one side has another note there"
        elif _is_task(path):
            try:
                texts = [_text(root, sides.get(n)) for n in (1, 2, 3)]
                files[path] = _blob(root, merge_task(*texts))
            except ValueError as exc:
                conflicts[path] = str(exc)
        else:
            both[path] = sides
    if both:
        # The three sides with nothing but these paths in them.
        trees = [
            _tree(root, {path: sides[n] for path, sides in both.items() if n in sides})
            for n in (1, 2, 3)
        ]
        base = _git(root, "commit-tree", trees[0], "-m", "base").strip()
        tips = [_git(root, "commit-tree", t, "-p", base, "-m", "side").strip() for t in trees[1:]]
        merged = _run(
            root, "merge-tree", "--write-tree", "-z", "--name-only", "--no-messages", *tips,
            ok=(0, 1),
        )
        tree, *names = merged.stdout.rstrip("\0").split("\0")
        conflicts.update(dict.fromkeys(names, ""))
        files |= {path: new for path, (_, new) in _changes(root, _EMPTY_TREE, tree).items()}
    if conflicts:
        return "", conflicts
    _set_entries(root, files, index)
    return _git(root, "write-tree", index=index).strip(), {}


def _in_two_places(root: Path, base: str, mine: str, theirs: str) -> dict[str, str]:
    """A note that each side moved to a place of its own is there twice."""
    here, there = (
        _by_id(root, {
            path: new for path, (old, new) in _changes(root, base, side).items()
            if _gone(old) and path.endswith(".md")
        })
        for side in (mine, theirs)
    )
    twice = {i for i in here.keys() & there.keys() - {""} if here[i] != there[i]}
    return {
        path: f"one note at two places: {here[i]} here, {there[i]} on the remote"
        for i in twice for path in (here[i], there[i])
    }


def _by_id(root: Path, versions: dict) -> dict[str, str]:
    """The keys of ``versions`` by the note id that each version holds."""
    blobs = _blobs(root, versions.values())
    return {
        str(parse_frontmatter(os.fsdecode(blobs[version]))[0].get("id") or ""): key
        for key, version in versions.items()
    }


def _make_room_for_sources(
    root: Path, base: str, ours: str, theirs: str, left: dict[str, dict[int, _Version]]
) -> str:
    """Two sides can each add a source under one title, and so at one path. They
    are two notes: the remote's stays, and ours moves to a free name with the
    files beside it. The links that our notes hold follow it. Our tree after
    that, or ``""`` when there is none."""
    files: dict[str, _Version] = {}
    mine = _changes(root, base, ours) if left else {}
    for path, sides in left.items():
        if not path.endswith(".md") or sides.keys() != {2, 3}:
            continue
        notes = [parse_frontmatter(_text(root, version))[0] for version in sides.values()]
        if any(n.get("type") != "source" for n in notes) or notes[0].get("id") == notes[1].get("id"):
            continue
        # A folder of its own, or one flat file.
        own = path.endswith("/source.md")
        stem, end = path.removesuffix("/source.md" if own else ".md"), "/" if own else ".md"
        n = 1
        while any(
            _git(root, "ls-tree", commit, "--", f"{stem}-{n}{end}".rstrip("/"))
            for commit in (ours, theirs)
        ):
            n += 1
        link = re.compile(re.escape(f"[[{stem}") + (r"(?=/)" if own else r"(?=\.md|[\]|#])"))
        naming = _run(root, "grep", "-l", "-z", "-F", "-e", f"[[{stem}", ours, "--", "*.md")
        for p in (name.partition(":")[2] for name in naming.stdout.split("\0")):
            if p in mine:
                text = _text(root, files.get(p, mine[p][1]))
                files[p] = _blob(root, link.sub(lambda _: f"[[{stem}-{n}", text))
        for p, (old, new) in mine.items():
            if _gone(old) and (p.startswith(stem + end) if own else p == path):
                files[f"{stem}-{n}{p.removeprefix(stem)}"] = files.get(p, new)
                files[p] = _NO_FILE
    return _tree(root, files, ours) if files else ""


def _is_task(path: str) -> bool:
    name = PurePosixPath(path)
    return name.suffix == ".md" and TASK_ID_RE.fullmatch(name.stem) is not None


def _settle_tasks(root: Path, merge_task: MergeTask) -> None:
    """In a merge that someone started by hand, combine the task notes that still
    are exactly as git left them, with conflict markers. All else is theirs."""
    base = _run(root, "merge-base", "HEAD", "MERGE_HEAD").stdout.strip()
    for path in filter(_is_task, _diff(root, "HEAD", "MERGE_HEAD")):
        left = _show(root, "AUTO_MERGE", path) or ""
        if not _MARKER_RE.search(left) or _live(root / path) != os.fsencode(left):
            continue
        texts = [_show(root, side, path) or "" for side in (base, "HEAD", "MERGE_HEAD")]
        with contextlib.suppress(ValueError):
            atomic_write_text(root / path, merge_task(*texts))
            _add(root, [path])


_NO_FILE: _Version = f"000000 {'0' * 40}"


def _tree(root: Path, files: dict[str, _Version], base: str = "--empty") -> str:
    """The tree of ``base``, or an empty one, with ``files`` put into it."""
    with tempfile.TemporaryDirectory() as folder:
        index = str(Path(folder, "index"))
        _git(root, "read-tree", base, index=index)
        _set_entries(root, files, index)
        return _git(root, "write-tree", index=index).strip()


def _set_entries(root: Path, files: dict[str, _Version], index: str) -> None:
    lines = [f"{version}\t{path}\0" for path, version in files.items()]
    _git(root, "update-index", "-z", "--index-info", stdin="".join(lines), index=index)


def _blob(root: Path, text: str) -> _Version:
    return f"100644 {_git(root, 'hash-object', '-w', '--stdin', stdin=text).strip()}"


def _blobs(root: Path, versions: Iterable[_Version]) -> dict[_Version, bytes]:
    """What each version holds, from one git call."""
    wanted = [version for version in dict.fromkeys(versions) if not _gone(version)]
    names = "".join(f"{version.split(' ')[1]}\n" for version in wanted)
    out, at, found = os.fsencode(_git(root, "cat-file", "--batch", stdin=names)), 0, {}
    for version in wanted:
        start = out.index(b"\n", at) + 1
        size = int(out[at:start].split()[-1])
        found[version] = out[start:start + size]
        at = start + size + 1
    return found


def _text(root: Path, version: _Version | None) -> str:
    return os.fsdecode(_blobs(root, [version])[version]) if version else ""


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
                continue  # a source that the merge moved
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


def _drop_merged_branches(root: Path, tip: str) -> None:
    """Remove the conflict branches whose work is on ``main`` now. The lease
    keeps one that another machine moved meanwhile."""
    merged = _git(
        root, "for-each-ref", f"--merged={tip}", "--format=%(objectname) %(refname:lstrip=3)",
        f"refs/remotes/{REMOTE}/{_CONFLICT_PREFIX}",
    )
    for line in merged.splitlines():
        old, branch = line.split(" ", 1)
        _run(
            root, "push", "-q", f"--force-with-lease=refs/heads/{branch}:{old}",
            REMOTE, f":refs/heads/{branch}", network=True,
        )


def _begin_indexed(root: Path) -> None:
    """In a clone that never synced, take its index to stand at ``HEAD``."""
    if not _rev(root, _INDEXED) and (head := _rev(root, "HEAD")):
        _git(root, "update-ref", _INDEXED, head)


def _index_new(cfg: Config, **options) -> None:
    """Index what changed since the last sync that indexed: what this one
    pulled, and what came in through a merge by hand or a sync that broke off.
    A failure never holds back the push; the next sync tries again."""
    root = cfg.vault_root
    tip = _rev(root, "HEAD")
    paths = _diff(root, _rev(root, _INDEXED) or _EMPTY_TREE, tip)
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
    _git(root, "update-ref", _INDEXED, tip)


def _advance(root: Path, ours: str | None, target: str) -> str:
    """Let git move ``main`` and the live files from ``ours`` to ``target``; why
    not, when a file that it would replace changed or went meanwhile. Then
    nothing moved.

    Git works on a copy of its index, under a lock that is provably ours, with
    both commits on record. So the next sync can clean up after a death.
    """
    git_dir = _git_dir(root)
    lock, index, start = git_dir / "index.lock", git_dir / "weave-index", ours or _EMPTY_TREE
    # Git would write a file again that someone moved or removed. In a sparse
    # checkout it is git that leaves files out, and it does not write those.
    if _config(root, "core.sparseCheckout", None) != "true":
        for path, versions in _changes(root, start, target).items():
            if not any(map(_gone, versions)) and not os.path.lexists(root / path):
                return f"{path} is gone here and changed on the remote"
    try:
        with open(lock, "xb") as mark:  # not as text: Windows would change the line end
            mark.write(_OUR_LOCK.encode())
    except FileExistsError:
        return f"another git process is at work in the vault, or one that died left {lock}"
    _git(root, "update-ref", "--stdin", stdin=f"update {_FROM} {start}\nupdate {_TO} {target}\n")
    try:
        Path(f"{index}.lock").unlink(missing_ok=True)
        if (git_dir / "index").exists():
            shutil.copy2(git_dir / "index", index)  # with its time: git compares by it
        move = ("read-tree", "-m", "-u", start, target)
        moved = _run(root, *move, index=str(index))
        if moved.returncode:
            # Git refuses before it touches a file, and then says the same again.
            again = _run(root, *move, "-n", index=str(index))
            if again.returncode and again.stderr == moved.stderr:
                _end_move(root, git_dir)
            else:
                _undo_unfinished_move(root)
            return moved.stderr.strip()
        _git(root, "update-ref", f"refs/heads/{BRANCH}", target, ours or "")
        os.replace(index, git_dir / "index")
        _end_move(root, git_dir)
        return ""
    except (OSError, VaultGitError) as exc:
        _undo_unfinished_move(root)
        return str(exc)


def _undo_unfinished_move(root: Path) -> None:
    """Put back the files that a move had changed when it died.

    A live file goes back when git was at it: it is the new version, a cut-off
    beginning of that, or missing. Any other text is someone's edit since then:
    it stays, and the sync merges it. When someone went on with git by hand, no
    file is touched. After a second death this can start again.
    """
    git_dir, target = _git_dir(root), _rev(root, _TO)
    if not target and not _locked(git_dir):
        return
    start, head = _rev(root, _FROM), _rev(root, "HEAD") or _EMPTY_TREE
    back: list[str] = []
    if target and head == target and _locked(git_dir) and (git_dir / "weave-index").exists():
        os.replace(git_dir / "weave-index", git_dir / "index")  # only this was left to do
    elif target and head == start and not _rev(root, "MERGE_HEAD"):
        changes = _changes(root, start, target)
        blobs = _blobs(root, [version for pair in changes.values() for version in pair])

        def moved(path: str) -> bool:
            old, new = map(blobs.get, changes[path])
            live = _live(root / path)
            return live is None or (live != old and new is not None and new.startswith(live))

        # Removals first: where case does not count, they can hit a file that stays,
        # and git can have left an empty folder in the place of a file.
        for path in [p for p, (old, _) in changes.items() if _gone(old) and moved(p)]:
            _remove(root, path)
        for path, (old, _) in changes.items():
            if not _gone(old) and moved(path):
                _write(root / path, old, blobs[old])
                back.append(path)
    _end_move(root, git_dir)
    if back:
        _add(root, back)


def _end_move(root: Path, git_dir: Path) -> None:
    if _rev(root, _TO):
        _git(root, "update-ref", "--stdin", stdin=f"delete {_TO}\ndelete {_FROM}\n")
    if _locked(git_dir):
        (git_dir / "weave-index").unlink(missing_ok=True)
        (git_dir / "index.lock").unlink()


def _locked(git_dir: Path) -> bool:
    """Whether git's lock is ours. Without the sync lock its writer is dead."""
    return _live(git_dir / "index.lock") == _OUR_LOCK.encode()


def _live(path: Path) -> bytes | None:
    """What a live file holds, as git stores it; None when there is none."""
    if path.is_symlink():
        return os.fsencode(os.readlink(path))
    return path.read_bytes() if path.is_file() else None


def _write(path: Path, version: _Version, blob: bytes) -> None:
    """Put a file in place in one step. A death can leave the copy beside it, but
    then the next try takes the same name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    copy = path.with_name(path.name + ".weave-part")
    copy.unlink(missing_ok=True)
    if version.startswith("120000 "):
        copy.symlink_to(os.fsdecode(blob))
    else:
        copy.write_bytes(blob)
        if version.startswith("100755 "):
            copy.chmod(0o755)
    os.replace(copy, path)


def _add(root: Path, paths: list[str]) -> None:
    """Take exactly these live files into git's index, with no scan of the vault."""
    _git(
        root, "update-index", "--add", "--remove", "--replace", "-z", "--stdin",
        stdin="".join(f"{path}\0" for path in paths),
    )


def _remove(root: Path, path: str) -> None:
    """Remove a live file, and the folders that are empty then."""
    with contextlib.suppress(FileNotFoundError, NotADirectoryError):
        (root / path).unlink()
    with contextlib.suppress(OSError):
        for folder in PurePosixPath(path).parents[:-1]:
            (root / folder).rmdir()


def _git_dir(root: Path) -> Path:
    return Path(_git(root, "rev-parse", "--absolute-git-dir").strip())


def _push(root: Path, refspec: str) -> str:
    """Push ``refspec``; what git said when that failed, else ``""``."""
    pushed = _run(root, "push", "-q", REMOTE, refspec, network=True)
    return "" if pushed.returncode == 0 else pushed.stderr.strip() or "git push failed"


def _check_unpushed_sizes(root: Path, tip: str) -> None:
    """A file that a later commit removed still blocks the push."""
    objects = _git(root, "rev-list", "--objects", tip, "--not", f"--remotes={REMOTE}")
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
