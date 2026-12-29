"""Whether a repo's reviewers miss its test tools or installed dependencies because nobody has set
``review_path`` (#307) or ``review_deps`` (#445) for it (#467).  A reviewer is told that its test
runner may be missing; this tells whoever can do something about it: the agent requesting a
review, once as it starts (``Service._tools_note``), and the human, for every repo at once
(``agent-bus doctor``).

Only a lockfile tracked by the commit counts, by its name: nothing is read, run or installed.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor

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
# How many repos doctor looks at under one allow-listed parent directory.
MAX_CHILDREN = 200


def _lockfiles(files: Iterable[str]) -> list[str]:
    """The project's own lockfiles among ``files``: at its root, or one directory down, the root's
    first."""
    found = []
    for path in files:
        *above, name = path.split("/")
        if name in LOCKFILES and len(above) <= 1 and not (above and above[0].lower() in _NOT_THE_PROJECTS):
            found.append(path)
    return sorted(found, key=lambda p: (p.count("/"), p))


def missing(config: cfg.Config, repo: str, files: Iterable[str]) -> dict[str, str]:
    """The settings no entry covering ``repo`` has, of those its tracked ``files`` call for, each
    with the lockfile that does: {"review_path": "go.mod"}.  Empty where its reviewers run no
    commands (``peer_commands``).  An empty list in the config is a choice, and says nothing."""
    if not config.peer_commands(repo):
        return {}
    found = _lockfiles(files)
    out = {}
    for key, names in (("review_path", LOCKFILES), ("review_deps", DEPS_LOCKFILES)):
        lock = next((p for p in found if os.path.basename(p) in names), None)
        if lock and not config.sets(repo, key):
            out[key] = lock
    return out


def files_at(repo: str, commit: str) -> list[str]:
    """The paths tracked by ``commit``; none if they can't be read."""
    env = snapshot._git_env(repo)
    if env is None:
        return []
    out = snapshot._git(repo, {**env, "GIT_NO_LAZY_FETCH": "1"}, "ls-tree", "-r", "-z", "--name-only", "--full-tree",
                        f"{commit}^{{tree}}")
    return [os.fsdecode(p) for p in (out or b"").split(b"\0") if p]


def notice(gaps: dict[str, str]) -> str:
    """For the agent requesting a review."""
    what = {"review_path": "directories of test tools", "review_deps": "installed dependencies"}
    named = " or ".join(f"`{k}` ({what[k]}; it tracks {snapshot.escaped(lock)})" for k, lock in gaps.items())
    return (f"Reviewers of this repo run commands, but agent-bus's config sets no {named} for it, so they may not "
            "be able to run even one test. The review goes on without. Only the human user's config can set this "
            "(`repos` in agent-bus's config.json): tell them. An empty list means it is left out on purpose, and "
            "ends this notice.")


def _is_repo(path: str) -> bool:
    return any(os.path.exists(os.path.join(path, d)) for d in (".git", ".jj"))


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
        out.update(dict.fromkeys([p for p in inside if _is_repo(p)][:MAX_CHILDREN]))
    return list(out)


def survey(config: cfg.Config) -> list[dict]:
    """Every allow-listed repo with something ``missing`` at its checked-out commit, for doctor:
    [{"repo", "missing"}]."""
    repos = [r for r in _repos(config) if config.peer_commands(r)
             and not (config.sets(r, "review_path") and config.sets(r, "review_deps"))]

    def look(repo: str) -> dict[str, str]:
        snap = snapshot.tracked(repo)
        return missing(config, repo, snap.files) if snap else {}

    with ThreadPoolExecutor(max_workers=8) as pool:
        return [{"repo": r, "missing": gaps} for r, gaps in zip(repos, pool.map(look, repos)) if gaps]
