"""Whether a repo's reviewers miss its test tools or installed dependencies because nobody has set
``review_path`` (#307) or ``review_deps`` (#445) for it (#467).  A reviewer is told that its test
runner may be missing; this tells whoever can do something about it: the agent requesting a
review, once as it starts (``Service._tools_note``), and the human, for every repo at once
(``agent-bus doctor``).

Only a lockfile tracked by the commit counts, by its name: nothing is read, run or installed.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import config as cfg
from . import deps, snapshot

# Lockfiles of projects whose tests need a toolchain that agent-bus's own PATH seldom has.
LOCKFILES = frozenset({*deps.RECORDED, "yarn.lock", "bun.lock", "bun.lockb", "go.mod", "uv.lock", "poetry.lock",
                       "Pipfile.lock", "pdm.lock", "Cargo.lock", "Gemfile.lock"})
# Those whose installs agent-bus can check against the head (deps._installed).
DEPS_LOCKFILES = frozenset(deps.RECORDED)
# A lockfile in one of these directories is test data or somebody else's project.
_NOT_THE_PROJECTS = frozenset({"test", "tests", "testdata", "fixtures", "examples", "example", "vendor",
                               "third_party", "node_modules"})
# How long one git command may take: this is only advice (codex-7 on PR #472).
GIT_S = 10


def _lockfiles(files: Iterable[str]) -> list[str]:
    """The project's own lockfiles among ``files``: at its root, or one directory down, the root's
    first."""
    found = []
    for path in files:
        *above, name = path.split("/")
        if name in LOCKFILES and len(above) <= 1 and not (above and above[0].lower() in _NOT_THE_PROJECTS):
            found.append(path)
    return sorted(found, key=lambda p: (p.count("/"), p))


def applies(config: cfg.Config, repo: str) -> bool:
    """Whether reviewers may run commands in ``repo`` (``peer_commands``, and only in a snapshot) while
    no entry covering it has one of the settings: only then is anything looked at
    (antigravity-1 on PR #472)."""
    return config.peer_commands(repo) and config.max_snapshot_bytes > 0 \
        and not (config.sets(repo, "review_path") and config.sets(repo, "review_deps"))


def missing(config: cfg.Config, repo: str, files: Iterable[str]) -> dict[str, str]:
    """The settings no entry covering ``repo`` has, of those its tracked ``files`` call for, each
    with the lockfile that does: {"review_path": "go.mod"}.  Empty where its reviewers run no
    commands.  An empty list in the config is a choice, and says nothing."""
    if not applies(config, repo):
        return {}
    found = _lockfiles(files)
    out = {}
    for key, names in (("review_path", LOCKFILES), ("review_deps", DEPS_LOCKFILES)):
        lock = next((p for p in found if os.path.basename(p) in names), None)
        if lock and not config.sets(repo, key):
            out[key] = lock
    return out


def files_at(repo: str, commit: str) -> list[str]:
    """The paths tracked by ``commit`` at its root and one directory down, all that ``_lockfiles``
    looks at; none if they can't be read.  Nor in a partial clone: git might fetch a missing
    directory, which a git older than 2.44 can't be told not to (codex-1 on PR #472)."""
    env = snapshot._git_env(repo)
    if env is None or snapshot.partial_clone(repo, GIT_S):
        return []
    # Git refuses GIT_LITERAL_PATHSPECS beside the others (antigravity-3).
    env = {k: v for k, v in env.items() if not (k.startswith("GIT_") and k.endswith("_PATHSPECS"))}

    def entries(*paths: str) -> list[tuple[str, str]]:  # (type, path)
        out = subprocess.run(["git", "ls-tree", "-z", "--full-tree", f"{commit}^{{tree}}", "--", *paths], cwd=repo,
                             env={**env, "GIT_NO_LAZY_FETCH": "1", "GIT_LITERAL_PATHSPECS": "1"},
                             capture_output=True, timeout=GIT_S, check=True).stdout
        recs = [r.partition(b"\t") for r in out.split(b"\0") if r]
        return [(meta.split()[1].decode(), os.fsdecode(path)) for meta, _, path in recs]

    try:
        top = entries()
        dirs = [f"{p}/" for kind, p in top if kind == "tree" and p.lower() not in _NOT_THE_PROJECTS]
        return [p for kind, p in top + (entries(*dirs) if dirs else []) if kind == "blob"]
    except (OSError, subprocess.SubprocessError):
        return []


def notice(gaps: dict[str, str]) -> str:
    """For the agent requesting a review."""
    what = {"review_path": "directories of test tools", "review_deps": "installed dependencies"}
    named = " or ".join(f"`{k}` ({what[k]}; it tracks {snapshot.escaped(lock)})" for k, lock in gaps.items())
    return (f"Reviewers of this repo run commands, but agent-bus's config sets no {named} for it, so they may not "
            "be able to run even one test. The review goes on without. Only the human user's config can set this "
            "(`repos` in agent-bus's config.json): tell them. An empty list means it is left out on purpose, and "
            "ends this notice.")


def _is_repo(path: str) -> bool:
    return any(os.path.exists(os.path.join(path, d)) for d in (".git", ".jj")) or cfg._is_bare_git(Path(path))


def _repos(config: cfg.Config) -> list[str]:
    """The repositories the allow-list covers: each entry that is one, else those directly in it."""
    out: dict[str, None] = {}
    for entry in config._repo_entries():
        top = os.path.realpath(os.path.expanduser(entry["path"]))
        if _is_repo(top):
            out[top] = None
            continue
        try:
            inside = sorted(e.path for e in os.scandir(top) if e.is_dir(follow_symlinks=False))
        except OSError:
            continue
        out.update(dict.fromkeys(p for p in inside if _is_repo(p)))
    return list(out)


def survey(config: cfg.Config) -> list[dict]:
    """Every allow-listed repo with something ``missing`` at its checked-out commit, for doctor:
    [{"repo", "missing"}], its paths escaped, to be printed (antigravity-2)."""
    if config.max_snapshot_bytes <= 0:
        return []
    repos = [r for r in _repos(config) if applies(config, r)]

    def look(repo: str) -> dict[str, str]:
        state, ids = snapshot.resolve_rev(repo, None)
        return missing(config, repo, files_at(repo, ids[0])) if state == "found" else {}

    with ThreadPoolExecutor(max_workers=8) as pool:
        return [{"repo": snapshot.escaped(r), "missing": {k: snapshot.escaped(p) for k, p in gaps.items()}} for r, gaps in zip(repos, pool.map(look, repos)) if gaps]
