"""The vault as a git repository: setup, sync, ignore rules and the sync lock.

Every git call on the vault lives here. A vault that is not the top level of
its own repository is not a git vault: nothing here runs on it, and it works
as it always did.

A sync never leaves a merge in the live files. It commits what changed,
fetches, merges with ``git merge-tree`` outside the working tree, and only
then moves the working tree to the finished result in one step.
"""

from __future__ import annotations

import contextlib
import os
import re
import socket
import sqlite3
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from thinkweave.core.config import Config
from thinkweave.core.fswrite import atomic_write_text, replace_between
from thinkweave.core.vault import parse_frontmatter

BRANCH = "main"
REMOTE = "origin"
_REMOTE_REF = f"refs/remotes/{REMOTE}/{BRANCH}"

# ``git merge-tree --write-tree`` arrived in this release.
MIN_GIT = (2, 38)
# GitHub refuses a push that holds a larger file.
MAX_FILE_BYTES = 100 * 1024 * 1024

# Seconds. The first commit of 17,000 notes on a Windows drive mount takes
# about ten minutes, so the local limit only ends a call that hangs. A stalled
# transfer ends sooner, through the low-speed limit in :func:`_run`.
LOCAL_TIMEOUT = 1800
NETWORK_TIMEOUT = 600
LOCK_WAIT = 60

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


class VaultGitError(RuntimeError):
    """A git step on the vault failed; the message says what to do."""


class MergeConflict(VaultGitError):
    """Both sides changed ``files`` in ways that do not combine."""

    def __init__(self, files: list[str]):
        self.files = files
        super().__init__(
            f"{len(files)} file(s) changed here and on the remote in ways that do "
            "not combine. Nothing was merged or pushed; your changes are committed "
            f"locally. To resolve: run `git merge {REMOTE}/{BRANCH}` in the vault, "
            "edit the files, `git add` them, then sync again."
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


def is_git_vault(vault_root: Path) -> bool:
    """True iff the vault is the top level of its own repository. A vault
    inside some other repository is not one. Makes no git call."""
    return (vault_root / ".git").exists()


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
        to_commit = _changed(root)
        return SetupResult(
            created=created,
            to_commit=len(to_commit),
            conversations=len(conversations),
            tracked_but_ignored=_paths(root, "ls-files", "-ci", "--exclude-standard"),
            too_large=_too_large(root, to_commit),
        )


def sync(cfg: Config) -> SyncResult:
    """Commit, pull, merge and push the vault's ``main``.

    Without a remote it only commits. Raises :class:`VaultGitError` when a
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
        return _sync(root)


def _sync(root: Path) -> SyncResult:
    result = SyncResult()
    has_remote = REMOTE in _git(root, "remote").split()
    refused = ""
    for _ in range(MAX_ROUNDS):
        result.committed += _commit(root, has_remote)
        if not has_remote:
            return result
        _fetch(root)
        ours, theirs = _rev(root, "HEAD"), _rev(root, _REMOTE_REF)
        if theirs and not (ours and _is_ancestor(root, theirs, ours)):
            behind = ours is None or _is_ancestor(root, ours, theirs)
            target = theirs if behind else _merge(root, ours, theirs)
            refused = _advance(root, target)
            if refused:
                continue
            result.pulled += _paths(
                root, "diff", "--name-only", "--no-renames", ours or _EMPTY_TREE, target
            )
            ours = target
        if ours == theirs:
            return result
        _check_unpushed_sizes(root)
        refused = _push(root)
        if not refused:
            result.pushed = True
            return result
        _fetch(root)
        if _rev(root, _REMOTE_REF) == theirs:
            break
    raise VaultGitError(f"the sync did not finish; your changes are committed. {refused}")


# --- Steps of a sync ---

_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _commit(root: Path, has_remote: bool) -> int:
    """Commit every change in the vault; the number of files committed."""
    branch = _run(root, "symbolic-ref", "-q", "--short", "HEAD").stdout.strip()
    if branch != BRANCH:
        raise VaultGitError(
            f"the vault is on {branch or 'no branch'}, and a sync works on {BRANCH}"
        )
    changed = _changed(root)
    if _ignore_conversations(root, changed):
        changed = _changed(root)
    if has_remote and (large := _too_large(root, changed)):
        raise VaultGitError(
            "GitHub refuses files over 100 MB. Nothing was committed. Move these "
            "out of the vault, or add them to its .gitignore:\n  " + "\n  ".join(large)
        )
    if changed:
        # Exactly the files checked above, with no second scan of the vault.
        _git(
            root, "update-index", "--add", "--remove", "--replace", "-z", "--stdin",
            stdin="\0".join(changed) + "\0",
        )
    merging = _rev(root, "MERGE_HEAD") is not None
    if not merging and _run(root, "diff", "--cached", "--quiet").returncode == 0:
        return 0
    _git(root, "commit", "-q", "-m", f"weave sync from {socket.gethostname()}")
    return len(changed)


def _fetch(root: Path) -> None:
    try:
        _git(root, "fetch", "-q", "--no-tags", "--prune", REMOTE, network=True)
    except VaultGitError as exc:
        raise VaultGitError(
            f"{exc}\nYour changes are committed and go out with the next sync."
        ) from exc


def _merge(root: Path, ours: str, theirs: str) -> str:
    """The commit that combines both sides, built outside the working tree.

    The one place where two versions of a vault file meet: ``.gitattributes``
    settles the append-only files, git's three-way merge the rest, and what is
    left raises.
    """
    merged = _run(
        root, "merge-tree", "--write-tree", "-z", "--name-only", "--no-messages",
        ours, theirs, ok=(0, 1),
    )
    tree, *files = merged.stdout.rstrip("\0").split("\0")
    if merged.returncode:
        raise MergeConflict(files)
    message = f"Merge {REMOTE}/{BRANCH}"
    return _git(root, "commit-tree", tree, "-p", ours, "-p", theirs, "-m", message).strip()


def _advance(root: Path, target: str) -> str:
    """Move ``main`` and the working tree to ``target``. Git refuses, and
    changes nothing, when a file it would replace changed meanwhile; the
    refusal is returned."""
    moved = _run(root, "merge", "--ff-only", "--no-autostash", "-q", target)
    return "" if moved.returncode == 0 else moved.stderr.strip()


def _push(root: Path) -> str:
    """Push ``main``; what git said when the push failed."""
    pushed = _run(root, "push", "-q", REMOTE, f"{BRANCH}:{BRANCH}", network=True)
    return "" if pushed.returncode == 0 else pushed.stderr.strip()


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


def _changed(root: Path) -> list[str]:
    """Vault-relative paths of every change git would commit."""
    out = _git(root, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")
    entries = [e for e in out.split("\0") if e]
    unmerged = [e[3:] for e in entries if "U" in e[:2] or e[:2] in ("AA", "DD")]
    if unmerged:
        raise VaultGitError(
            "a merge in the vault is not finished. Resolve these files and "
            "`git add` them, then sync again:\n  " + "\n  ".join(unmerged)
        )
    return [e[3:] for e in entries]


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
def _sync_lock(cfg: Config) -> Iterator[None]:
    """One sync at a time on a machine. A SQLite lock waits, works on every
    platform, and goes away with a process that dies."""
    cfg.weave_dir.mkdir(parents=True, exist_ok=True)
    lock = sqlite3.connect(
        cfg.weave_dir / "sync-lock.db", timeout=LOCK_WAIT, isolation_level=None
    )
    try:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            raise VaultGitError(
                f"another sync of this vault did not finish within {LOCK_WAIT} s ({exc})"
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


def _rev(root: Path, name: str) -> str | None:
    return _run(root, "rev-parse", "-q", "--verify", name).stdout.strip() or None


def _is_ancestor(root: Path, older: str, newer: str) -> bool:
    return _run(root, "merge-base", "--is-ancestor", older, newer, ok=(0, 1)).returncode == 0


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
    options = ["commit.gpgSign=false", f"core.hooksPath={os.devnull}"]
    if network:
        ssh = env.get("GIT_SSH_COMMAND") or _config(root, "core.sshCommand", env) or "ssh"
        env["GIT_SSH_COMMAND"] = f"{ssh} -o BatchMode=yes -o ConnectTimeout=15"
        options += ["http.lowSpeedLimit=1", "http.lowSpeedTime=30"]
    if args[0] in ("commit", "commit-tree", "merge"):
        for key, fallback in (("user.name", "thinkweave"), ("user.email", "thinkweave@localhost")):
            if not _config(root, key, env):
                options.append(f"{key}={fallback}")
    command = ["git", *(part for o in options for part in ("-c", o)), *args]
    limit = NETWORK_TIMEOUT if network else LOCAL_TIMEOUT
    with subprocess.Popen(
        command, cwd=root, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        try:
            out, err = process.communicate(os.fsencode(stdin), timeout=limit)
        except subprocess.TimeoutExpired:
            # Terminate, not kill: git then removes its own index.lock.
            process.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(5)
            process.kill()
            raise VaultGitError(f"`git {args[0]}` did not finish within {limit} s") from None
    done = subprocess.CompletedProcess(
        command, process.returncode, os.fsdecode(out), err.decode("utf-8", "replace")
    )
    if ok and done.returncode not in ok:
        raise VaultGitError(f"`git {args[0]}` failed: {done.stderr.strip()}")
    return done


def _config(root: Path, key: str, env: dict[str, str]) -> str:
    return subprocess.run(
        ["git", "config", "--get", key], cwd=root, env=env, capture_output=True, text=True
    ).stdout.strip()
