"""A review job run by the head's own build, for a repository that opts in (#181).

In a repository listed in ``self_hosted_reviews`` (never the older, prompts-only
``self_hosted_prompts``), the installed worker claims a review job as usual and then hands
the whole job to the agent-bus build of the head under review: it builds the head's flake from its pinned read-only snapshot
(``nix build path:<snapshot>#default^out``, cached per head commit), checks that build speaks this
hand-off protocol, and runs its ``agent-bus run-job`` as a child under the installed worker's
lease.  The installed worker stays the supervisor: it keeps the lease alive, stays the job's
recorded process (so ``agent-bus cancel`` reaches both), and reports a child that dies.

The shared database must never be migrated by the head: if the head's ``db.py`` defines
other migrations or changes the installed build's schema (compared with ``ast``, never run),
the installed build runs the job; new tables, and indexes on them, are fine (#217), since
nothing creates them.  So it does when the head can't be built in time, isn't an agent-bus flake, or its
build doesn't speak ``PROTOCOL``, each with the reason in the prompt and in a ``prompts`` event.

The hand-off contract (protocol 2), between the installed build and the head's:
- ``<head build>/bin/agent-bus self-host-info`` prints ``{"protocol": 2}`` without opening the
  database or the config, with ``"features"``: what else its worker handles (``FEATURES``), so
  a job that needs one it doesn't name runs on the installed build.
- ``<head build>/bin/agent-bus run-job <job>`` with ``AGENT_BUS_HANDOFF="<job> <owner> <head>"``
  in its environment runs that job under the supervisor's lease ``owner`` instead of claiming
  it, opens the database without creating or migrating anything, and leaves a job it fails
  on an unexpected error running, for the supervisor to report.
- Every message it posts for the job carries ``job:<job>`` as its session (#185): the
  supervisor counts only those, and the job's ``turn_start`` events, as the head's worker
  having started.  (Protocol 1's workers posted their notices unattributed.)
"""

from __future__ import annotations

import ast
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable

from . import config as cfg

PROTOCOL = 2
# What this build's worker handles beyond the protocol, named in ``self-host-info``: a job
# that needs one runs on the installed build when the head's build doesn't name it (an older
# build would ignore it).  "read_repos": a thread's other repositories to read (#118).
# "peer_commands": the repos key that lets reviewers run commands in a writable copy (#17); a
# build without it refuses the config such a key is in.  "evidence_amends": evidence items a
# later request added or replaced, stamped with their round (#265); an older worker would tell a
# resumed reviewer they are unchanged, and its verdict would then count them as seen.
# "root_base": a review of a repository's first commit, on the root base (#295); an older
# worker would hand git the all-zero id.  "review_path": the repos key naming directories a
# reviewer's commands may put on PATH (#307); a build without it refuses the config it is in.
# "read_slots": a command turn masks the read slots of other jobs (#17); an older worker's
# command turns would read them.  "agy_commands": the MCP server has the run_in_copy tool and the
# worker runs Antigravity's commands through it (#17, t-ea190e); an older build ignores
# offline_commands, and an older MCP server lacks the tool (AntigravityAdapter.commands_unavailable).
# "claude_commands": the worker runs a Claude reviewer's commands through that tool too (#17); an
# older build refuses a config that sets offline_commands on a Claude participant.
# "writable": the repos key peer_writes, and every command turn masks writable_root, where change
# workspaces are, and every recorded workspace wherever it is (#17 stage 2); an older worker's
# command turns could read another thread's.
# "bwrap_lookup": a command turn's bwrap is agent-bus's pick (the config's ``bwrap_path``, a fixed
# place's or Codex's own), never one on the worker's PATH (#378); an older worker's command turns
# launch, and are fingerprinted, by the PATH of whatever started them.
# "agy_search": the MCP server has the search_head tool, the only one a peer turn with a search
# grant is offered (headsearch.py, t-29d3ba); an Antigravity read-only review turn whose installed
# server doesn't name it stays on its plugin-free profile (AntigravityAdapter.search_unavailable).
# "agy_pages": the MCP server has the open_page tool (openpage.py, #462); an Antigravity turn whose
# installed server doesn't name it isn't offered pages (AntigravityAdapter.pages_unavailable).
# "review_deps": the repos key naming installed dependencies reviewers may read (#445); a build
# without it refuses the config it is in.  "only_when_named": likewise the participants key (#479).
FEATURES = ("read_repos", "peer_commands", "evidence_amends", "root_base", "review_path", "upstream_sources",
            "read_slots", "agy_commands", "claude_commands", "writable", "bwrap_lookup", "agy_search",
            "review_deps", "agy_pages", "only_when_named")
ENV = "AGENT_BUS_HANDOFF"
# What the head's schema adds to the installed build's (#217), for its worker's database guard
# to refuse whatever another build may have created under those names since check_live.
ADDS_ENV = "AGENT_BUS_HEAD_ADDS"
DB_PATH = "src/agent_bus/db.py"
MAX_BYTES = 512 * 1024
# What a database's shape depends on: the tables and indexes every open creates, the table
# only a migration creates, the migrations themselves, the constructor that runs them, the
# connection wrapper it builds first and the guard a head's worker opens it with (any edit
# to one counts).
SCHEMA_NAMES = ("SCHEMA", "CLI_VERSION_TIMEOUTS", "_SCHEMA_ACTIONS", "_no_schema_changes", "_LockedConn")
BUS_NAMES = ("SESSION_COLUMNS", "__init__", "_needs_migration", "_migrate")
# What a fallback says an edit to one of those names changes, when not the schema or its
# migrations (#237): the guard (with the actions it refuses) and the wrapper change neither,
# though an edit still counts.
GUARD = "the head worker's database guard"
CHANGES = {"_SCHEMA_ACTIONS": GUARD, "_no_schema_changes": GUARD, "_LockedConn": "the database connection wrapper"}
# How a reason naming only the guard or the wrapper starts, before any SQL text it may quote
# (#243's codex-1): a head's (``schema_change``) or a base's (``refusal``).
_NOT_MIGRATIONS = (*(f"it changes {c}:" for c in dict.fromkeys(CHANGES.values())), *dict.fromkeys(CHANGES.values()))
PROBE_TIMEOUT_S = 30
KEEP_S = 7 * 24 * 3600  # an unused head build's cache entry (a GC root) is dropped after this


class Unusable(Exception):
    """Why the head's build can't run this job: a short reason, for the prompt and an event."""


# ------------------------------------------------------------ the database's shape


def _parts(source: str) -> dict[str, ast.AST]:
    """What ``db.py``'s ``source`` binds each of ``SCHEMA_NAMES`` (at the top level) and
    ``BUS_NAMES`` (in ``Bus``) to: one def or one plain ``NAME = value`` each.  Raises
    Unusable otherwise."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError) as e:
        raise Unusable(f"its {DB_PATH} is not valid Python") from e
    found: dict[str, list[ast.AST]] = {}

    def note(node: ast.stmt, names: tuple) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name in names:
                found.setdefault(node.name, []).append(node)
            return
        targets = (node.targets if isinstance(node, ast.Assign) else
                   [node.target] if isinstance(node, (ast.AnnAssign, ast.AugAssign)) else [])
        plain = isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
        for name in sorted({n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)} & set(names)):
            # Only a plain `NAME = value` is read; any other binding (`NAME += ...`) counts twice.
            found.setdefault(name, []).extend([node.value] if plain else [node, node])

    for node in tree.body:
        note(node, SCHEMA_NAMES)
        if isinstance(node, ast.ClassDef) and node.name == "Bus":
            for item in node.body:
                note(item, BUS_NAMES)
    missing = [n for n in (*SCHEMA_NAMES, *BUS_NAMES) if n not in found]
    if missing:
        raise Unusable(f"its {DB_PATH} has no {', '.join(missing)}")
    twice = [n for n in (*SCHEMA_NAMES, *BUS_NAMES) if len(found[n]) > 1]
    if twice:
        raise Unusable(f"its {DB_PATH} binds {', '.join(twice)} more than once")
    return {n: found[n][0] for n in found}


def schema_fingerprint(source: str) -> str:
    """A hash of the schema and migrations ``db.py``'s ``source`` defines (comments and
    layout don't count).  Raises Unusable when they can't be found."""
    parts = _parts(source)
    text = "\n".join(f"{n}={ast.dump(parts[n])}" for n in (*SCHEMA_NAMES, *BUS_NAMES))
    return hashlib.sha256(text.encode()).hexdigest()


def installed_source() -> str:
    from . import db
    return Path(db.__file__).read_text()


def installed_fingerprint() -> str:
    return schema_fingerprint(installed_source())


# SQL is read, never run (#217): its tokens, with string literals and quoted names kept whole
# and comments and whitespace (SQLite's: ASCII only, codex-1) dropped.  Operators are SQLite's,
# one at a time, so a comment right after one is still a comment (antigravity-1).  Anything
# else (an unterminated quote or comment, a character outside ASCII, which SQLite may read as
# part of a name) can't be read.
_SQL = re.compile(r"""(?P<skip>[ \t\n\f\r]+|--[^\n]*|/\*.*?\*/)"""
                  r"""|(?P<tok>'(?:[^']|'')*'|"(?:[^"]|"")*"|`(?:[^`]|``)*`|\[[^\]]*\]"""
                  r"""|[A-Za-z_][A-Za-z0-9_$]*|[0-9]+(?:\.[0-9]+)?|[(),;]"""
                  r"""|->>|->|<<|>>|<=|>=|==|!=|<>|\|\||(?!/\*)[.=<>!|+*/%&~-])|(?P<bad>.)""", re.S)
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_TABLE = ["CREATE", "TABLE", "IF", "NOT", "EXISTS"]
# Tables SQLite may answer for without their being in the database (eponymous virtual tables,
# codex-4): a head's new table of that name, missing from the database, would read them.
_BUILT_IN = ("dbstat", "json_each", "json_tree", "jsonb_each", "jsonb_tree", "generate_series", "carray",
             "completion", "fts3tokenize", "fts5vocab", "rtree", "zipfile")


def _statements(sql: str) -> list[tuple[str, ...]]:
    """``sql``'s statements, each as its tokens.  Raises Unusable for SQL it can't read."""
    out: list[tuple[str, ...]] = []
    stmt: list[str] = []
    depth = 0
    for m in _SQL.finditer(sql):
        if m["bad"] is not None:
            raise Unusable(f"its {DB_PATH}'s SCHEMA can't be read as SQL (at {m['bad']!r})")
        tok = m["tok"]
        if tok is None:
            continue
        depth += {"(": 1, ")": -1}.get(tok, 0)
        if depth < 0:
            break
        if tok == ";" and depth == 0:
            if stmt:
                out.append(tuple(stmt))
            stmt = []
        else:
            stmt.append(tok)
    if depth:
        raise Unusable(f"its {DB_PATH}'s SCHEMA can't be read as SQL (unbalanced parentheses)")
    if stmt:
        out.append(tuple(stmt))
    return out


def _created(stmt: tuple[str, ...]) -> str | None:
    """The name (lower-cased, unquoted) of what ``stmt`` creates, if it is a CREATE."""
    up = [t.upper() for t in stmt]
    i = 1
    while i < len(up) and up[i] in ("UNIQUE", "TEMP", "TEMPORARY", "VIRTUAL"):
        i += 1
    if up[:1] != ["CREATE"] or up[i:i + 1] not in (["TABLE"], ["INDEX"], ["VIEW"], ["TRIGGER"]):
        return None
    i += 4 if up[i + 1:i + 4] == ["IF", "NOT", "EXISTS"] else 1
    return stmt[i].strip("'\"`[]").lower() if i < len(stmt) else None


def _added(stmt: tuple[str, ...], taken: set[str], tables: set[str]) -> str | None:
    """The name of the new table (``CREATE TABLE IF NOT EXISTS <name> (``) or of the new
    index on one of the new ``tables`` (``CREATE [UNIQUE] INDEX IF NOT EXISTS <name> ON
    <table> (``) ``stmt`` adds, a plain name not in ``taken``; None for anything else."""
    up = [t.upper() for t in stmt]
    if up[:5] == _TABLE and up[6:7] == ["("]:
        name = stmt[5]
    elif up[:5] == ["CREATE", "INDEX", "IF", "NOT", "EXISTS"] or up[:6] == ["CREATE", "UNIQUE", "INDEX", "IF", "NOT",
                                                                             "EXISTS"]:
        i = 5 if up[1] == "INDEX" else 6
        if len(stmt) < i + 4 or up[i + 1] != "ON" or stmt[i + 2].lower() not in tables or stmt[i + 3] != "(":
            return None
        name = stmt[i]
    else:
        return None
    if not _NAME.match(name) or name.lower().startswith(("sqlite_", "pragma_")) or name.lower() in _BUILT_IN \
            or name.lower() in taken:
        return None
    return name.lower()


def _new_attribute(stmt: ast.stmt, known: set[str]) -> bool:
    """Whether ``stmt`` only stores a constant in an attribute of ``self`` that the installed
    build's ``Bus`` never names (not in ``known``): ``self.reap_only = None``, say."""
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        target, value = stmt.targets[0], stmt.value
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        target, value = stmt.target, stmt.value
    else:
        return False
    return (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self"
            and target.attr not in known and isinstance(value, ast.Constant))


def _bus_names(source: str) -> set[str]:
    """Every name ``Bus`` in ``source`` binds in its class body or reads or sets on ``self``."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.ClassDef) and node.name == "Bus":
            out = {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    out.add(item.name)
                elif isinstance(item, (ast.Assign, ast.AnnAssign)):
                    for t in item.targets if isinstance(item, ast.Assign) else [item.target]:
                        out |= {n.id for n in ast.walk(t) if isinstance(n, ast.Name)}
            return out
    return set()


def _same_init(mine: ast.AST, theirs: ast.AST, known: set[str]) -> bool:
    """Whether the head's ``Bus.__init__`` (``theirs``) is the installed build's (``mine``) with
    at most some ``_new_attribute`` statements added (#265: a plain attribute in it made #282's
    first pass fall back to the installed build).  Everything else, order included, must match."""
    if not isinstance(theirs, ast.FunctionDef):
        return False
    kept = [s for s in theirs.body if not _new_attribute(s, known)]
    if len(kept) == len(theirs.body):
        return False
    return ast.dump(mine) == ast.dump(ast.FunctionDef(**{**{f: getattr(theirs, f) for f in theirs._fields},
                                                         "body": kept}))


def schema_change(installed: str, head: str) -> tuple[str | None, set[str]]:
    """Whether a build whose ``db.py`` is ``head`` can share the database a build with
    ``installed`` keeps (#217): (None, the names of the tables and indexes it adds) if it
    can, else (why not, set()).  It can when everything but ``SCHEMA`` is the same, and its
    ``SCHEMA`` keeps every statement of the installed build's and adds only new tables
    (``CREATE TABLE IF NOT EXISTS``) and indexes on them.  Nothing creates those in the
    shared database: the head's worker opens it with ``Bus(migrate=False)`` (the same
    constructor and guard), which refuses rows of any table the database didn't have when
    it opened, so code of the head's that queries a new table fails rather than reading
    anything, even if another build creates a table of that name meanwhile.  ``Bus.__init__``
    may also add attributes the installed build never names (``_same_init``).  Raises
    Unusable when a source can't be read."""
    mine, theirs = _parts(installed), _parts(head)
    for n in (*SCHEMA_NAMES, *BUS_NAMES):
        if n == "__init__" and _same_init(mine[n], theirs[n], _bus_names(installed)):
            continue
        if n != "SCHEMA" and ast.dump(mine[n]) != ast.dump(theirs[n]):
            return f"it changes {CHANGES.get(n, 'the database schema or its migrations')}: {n}", set()
    if ast.dump(mine["SCHEMA"]) == ast.dump(theirs["SCHEMA"]):
        return None, set()
    sql = [p["SCHEMA"].value if isinstance(p["SCHEMA"], ast.Constant) and isinstance(p["SCHEMA"].value, str)
           else None for p in (mine, theirs)]
    timeouts = mine["CLI_VERSION_TIMEOUTS"]
    if None in sql or not (isinstance(timeouts, ast.Constant) and isinstance(timeouts.value, str)):
        return "it changes the database schema or its migrations: SCHEMA isn't one string", set()
    old, new = _statements(sql[0]), _statements(sql[1])
    for s in old:
        if s not in new:
            name = _created(s) or " ".join(s[:3])
            if any(_created(t) == name for t in new):
                return f"it changes the database schema or its migrations: {name}", set()
            return (f"its database schema has no {name}, which the installed build's has (is the installed build "
                    "newer than the head?)"), set()
    taken = {_created(s) for s in old + _statements(timeouts.value)} - {None}
    tables: set[str] = set()
    added: set[str] = set()
    for s in new:
        if s in old:
            continue
        name = _added(s, taken | added, tables)
        if name is None:
            return (f"it changes the database schema or its migrations: {' '.join(s[:7])} ... isn't a new table "
                    "or an index on one"), set()
        added.add(name)
        if s[1].upper() == "TABLE":
            tables.add(name)
    return None, added


def _same(name: str, a: ast.AST, b: ast.AST) -> bool:
    """Whether ``name``'s two bindings match: as code, or for ``SCHEMA`` as SQL statements,
    so a comment or whitespace edit to it doesn't count (#243's codex-2)."""
    if name == "SCHEMA" and all(isinstance(x, ast.Constant) and isinstance(x.value, str) for x in (a, b)):
        try:
            return _statements(a.value) == _statements(b.value)
        except Unusable:
            pass
    return ast.dump(a) == ast.dump(b)


def refusal(head: str, base: Callable[[], str | None] | None = None) -> tuple[str | None, set[str]]:
    """``schema_change`` from the installed build's ``db.py`` to the head's ``head``.  When
    it refuses and ``base()`` (the base's ``db.py``, or None) has the head's schema and
    migrations, it says the difference is the base's, not the head's (#217's #218)."""
    installed = installed_source()
    why, added = schema_change(installed, head)
    if why is None or base is None:
        return why, added
    try:
        source = base()
        if source is None or schema_fingerprint(source) != schema_fingerprint(head):
            return why, added
        newer = bool(schema_change(source, installed)[1])  # tables, not only a new attribute
    except Unusable:
        return why, added
    # Only an installed build that adds tables to the base's tells a direction (codex-3).
    guess = " (the installed build has tables the base doesn't: is it newer than the base?)" if newer else ""
    # Only the guard or the wrapper differing is named as such (#241), as for a head's change.
    mine, theirs = _parts(installed), _parts(source)
    differ = [n for n in (*SCHEMA_NAMES, *BUS_NAMES) if not _same(n, mine[n], theirs[n])]
    what = list(dict.fromkeys(CHANGES.get(n) for n in differ))
    if what and None not in what:
        return (f"{' and '.join(what)} in this base already differ{'s' if len(what) == 1 else ''} from the "
                f"installed build's, and this head doesn't change {'it' if len(what) == 1 else 'them'}"), set()
    return (f"this base's database schema or migrations already differ from the installed build's{guess}, "
            "and this head doesn't change them"), set()


def _read(snap, path: str) -> str:
    if path not in snap.files:
        raise Unusable(f"it has no {path}")
    try:
        fd = os.open(os.path.join(snap.path, path), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise Unusable(f"its {path} is not a regular file")
            data = f.read(MAX_BYTES + 1)
    except OSError as e:
        raise Unusable(f"its {path} could not be read") from e
    if len(data) > MAX_BYTES:
        raise Unusable(f"its {path} is over {MAX_BYTES // 1024} KiB")
    return data.decode("utf-8", "replace")


def check_package(out: str, source: str) -> None:
    """Raise Unusable unless the build at ``out`` packages a db.py with the schema and
    migrations of ``source``, the head's that ``check`` accepted: what runs, not only the
    source it was built from."""
    found = sorted(Path(out).glob("lib/python*/site-packages/agent_bus/db.py"))
    if len(found) != 1:
        raise Unusable("its build has no single agent_bus/db.py")
    try:
        packaged = found[0].read_text(errors="replace")
    except OSError as e:
        raise Unusable(f"its build's agent_bus/db.py could not be read ({e})") from None
    if schema_fingerprint(packaged) != schema_fingerprint(source):
        raise Unusable("its build's database schema or migrations differ from its source's")


def check(snap, live: Callable[[], set[str]] | None = None, base: Callable[[], str | None] | None = None) -> str:
    """Raise Unusable unless the head's full read-only copy ``snap`` is an agent-bus flake
    whose database schema and migrations can share the installed build's database
    (``schema_change``), and the database (``live()``: the lower-cased names of everything
    it has) has nothing already named like what the head's schema adds: something left by
    another build, whose shape the head might misread.  ``base`` is as for ``refusal``.
    Returns the head's db.py, for ``check_package``."""
    if snap is None or not snap.path or snap.mode != "full":
        why = snap.reason if snap is not None and snap.reason else f"it is {getattr(snap, 'mode', 'missing')}"
        raise Unusable(f"there is no full read-only copy of the head ({why})")
    if "flake.nix" not in snap.files:
        raise Unusable("it has no flake.nix")
    source = _read(snap, DB_PATH)
    why, _ = refusal(source, base)
    if why:
        # Why that matters, after a schema or migration reason only: an edit to the guard or
        # the wrapper migrates nothing (#241).
        raise Unusable(why if why.startswith(_NOT_MIGRATIONS)
                       else f"{why}, and the shared database is never migrated by a head")
    if live:
        check_live(source, live)
    return source


def check_live(source: str, live: Callable[[], set[str]]) -> set[str]:
    """Raise Unusable if the database (``live()``: the lower-cased names of everything it
    has) already has something named like what the head's db.py ``source`` adds to the
    installed build's schema: left by another build, in a shape the head may not expect.
    The worker checks before the build and again just before the head's worker starts
    (codex-2), and passes the names (returned) to that worker (``child_env``), whose
    database guard refuses them whatever happens meanwhile (antigravity-3)."""
    added = schema_change(installed_source(), source)[1]
    clash = sorted(added & live())
    if clash:
        raise Unusable(f"the shared database already has {', '.join(clash)}, which its schema adds: "
                       "left by another build, in a shape the head may not expect")
    return added


# ------------------------------------------------------------ predicted at request time


SELF_PATH = "src/agent_bus/headbuild.py"
PREDICTED = ("flake.nix", SELF_PATH, DB_PATH)
PREDICT_TIMEOUT_S = 5  # in all: the prediction is optional, and request_review waits on it


def protocol_of(source: str) -> int | None:
    """The hand-off protocol a head's ``headbuild.py`` ``source`` defines: its one top-level
    binding of ``PROTOCOL``, a plain ``PROTOCOL = <int>``, read with ``ast`` (never run).
    None if there's no such literal, or anything else at the top level binds it too."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None
    found = []
    for node in tree.body:
        targets = (node.targets if isinstance(node, ast.Assign) else
                   [node.target] if isinstance(node, (ast.AnnAssign, ast.AugAssign)) else [])
        if any(isinstance(n, ast.Name) and n.id == "PROTOCOL" for t in targets for n in ast.walk(t)):
            found.append(node)
    if len(found) != 1 or not isinstance(found[0], ast.Assign) or len(found[0].targets) != 1 \
            or not isinstance(found[0].targets[0], ast.Name):
        return None
    value = found[0].value
    return value.value if isinstance(value, ast.Constant) and type(value.value) is int else None


def _head_files(repo: str, head: str) -> dict[str, str | None] | None:
    """What git says about ``PREDICTED`` at ``head``, each path on its own: None for one the
    commit doesn't have, its text for headbuild.py and db.py ("" for flake.nix, never read),
    and no entry for one it can't tell about (not fetched in a partial clone, not a regular
    file, over MAX_BYTES).  None if the commit's tree can't be read.  All of it within
    PREDICT_TIMEOUT_S, with no lazy fetching."""
    deadline = time.monotonic() + PREDICT_TIMEOUT_S

    def run(argv: list[str], env: dict | None = None, stdin: bytes | None = None) -> bytes | None:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        try:
            proc = subprocess.run(argv, cwd=repo, env=env, input=stdin, capture_output=True, timeout=left)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return proc.stdout if proc.returncode == 0 else None

    # snapshot._git_env's choice, under this deadline: its `jj git root` may take a minute.
    env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    if not (os.path.exists(os.path.join(repo, ".git")) or cfg.vcs(repo) == "git"):
        if cfg.vcs(repo) != "jj":
            return None
        root = run(["jj", "git", "root", "--ignore-working-copy"])
        if not root or not root.strip():
            return None
        env["GIT_DIR"] = root.decode("utf-8", "replace").strip()
    git = lambda *argv, stdin=None: run(["git", "--no-replace-objects", *argv], env, stdin)  # noqa: E731

    # Membership from the commit's trees (antigravity-1): in a partial clone a blob can be
    # missing locally although the commit has it, which only means "can't tell".
    out = git("ls-tree", "-r", "-z", "--full-tree", f"{head}^{{tree}}", "--", *PREDICTED)
    if out is None:
        return None
    entries: dict[str, tuple[str, str]] = {}
    for rec in out.split(b"\0"):
        meta, _, path = rec.decode("utf-8", "replace").partition("\t")
        parts = meta.split()
        if len(parts) == 3:
            entries[path] = (parts[0], parts[2])
    files: dict[str, str | None] = {p: None for p in PREDICTED if p not in entries}
    if "flake.nix" in entries:
        files["flake.nix"] = ""
    for path in (SELF_PATH, DB_PATH):
        if path not in entries or entries[path][0] not in ("100644", "100755"):
            continue
        oid = entries[path][1]
        rec = git("cat-file", "--batch-check=%(objecttype) %(objectsize)", stdin=f"{oid}\n".encode())
        parts = rec.decode().split() if rec is not None else []
        if len(parts) != 2 or parts[0] != "blob" or not parts[1].isdigit() or int(parts[1]) > MAX_BYTES:
            continue  # not fetched here (missing), or too big to read
        data = git("cat-file", "blob", oid)
        if data is not None:
            files[path] = data.decode("utf-8", "replace")
    return files


def db_at(repo: str, commit: str) -> str | None:
    """``commit``'s db.py in ``repo``, read from git as ``predict`` reads the head's, or None."""
    return (_head_files(repo, commit) or {}).get(DB_PATH)


def predict(repo: str, head: str, base: str | None = None) -> str | None:
    """Why the head's own build won't run a review of ``head`` in ``repo``, as far as its
    files at that commit tell (#188): no flake.nix, another hand-off protocol, or a
    database schema the installed build's database can't be shared with (``refusal``; the
    ``base`` commit's db.py says whose difference that is).  The files are read from git
    and parsed with ``ast``, never run.  None when nothing rules the head's build out (or
    git can't say, or a file can't be parsed): its build and checks can still fail.  Never
    raises."""
    try:
        files = _head_files(repo, head)
        if files is None:
            return None
        if "flake.nix" in files and files["flake.nix"] is None:
            return "it has no flake.nix"
        if files.get(SELF_PATH) is not None:
            theirs = protocol_of(files[SELF_PATH])
            if theirs is not None and theirs != PROTOCOL:
                return f"its {SELF_PATH} sets hand-off protocol {theirs}, the installed build's is {PROTOCOL}"
        if DB_PATH not in files:
            return None
        if files[DB_PATH] is None:
            return f"it has no {DB_PATH}"
        try:
            return refusal(files[DB_PATH], (lambda: db_at(repo, base)) if base else None)[0]
        except Unusable as e:
            return str(e)
    except Exception:  # noqa: BLE001 - optional: a parser or formatting limit only means "can't tell"
        return None


# ------------------------------------------------------------ building it


def cache_dir() -> Path:
    return cfg.state_dir() / "head-builds"


def _ready(link: Path) -> str | None:
    """The store path ``link`` points to, when it holds an executable bin/agent-bus."""
    if not link.is_symlink():
        return None
    out = os.path.realpath(link)
    return out if os.access(os.path.join(out, "bin", "agent-bus"), os.X_OK) else None


def find_nix() -> str | None:
    return shutil.which("nix")


def _lock(path: Path, op: int, timeout: float, cancelled: Callable[[], bool], what: str) -> int:
    """``path`` opened and flocked with ``op``, waiting up to ``timeout`` seconds.  Raises
    Unusable on the timeout or ``cancelled()``."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, op | fcntl.LOCK_NB)
                fd, held = None, fd
                return held
            except BlockingIOError:
                if cancelled():
                    raise Unusable("the review was cancelled") from None
                if time.monotonic() >= deadline:
                    raise Unusable(f"{what} took over {int(timeout)} s") from None
                time.sleep(0.5)
    finally:
        if fd is not None:
            os.close(fd)


def build(snap, head: str, timeout: float, cancelled: Callable[[], bool],
          building: Callable[[], None] = lambda: None) -> tuple[str, int]:
    """The head's build (its store path), from the cache or built now within ``timeout``
    seconds, and a shared hold on its cache entry: no prune removes it (its GC root) until
    the caller closes that descriptor.  One build per head at a time; ``building()`` is
    called once when the head isn't in the cache yet, before waiting for another build of
    it or starting one.  Raises Unusable (also when ``cancelled()``)."""
    nix = find_nix()
    if not nix:
        raise Unusable("nix is not on PATH")
    top = cache_dir()
    top.mkdir(parents=True, exist_ok=True, mode=0o700)
    link = top / head
    deadline = time.monotonic() + timeout
    said = not _ready(link)
    if said:
        building()  # before the lock: another worker's build of it may take minutes (#188)
    fd = _lock(top / f".{head}.lock", fcntl.LOCK_EX, timeout, cancelled, "another build of it")
    try:
        out = _ready(link)
        if out:
            os.utime(link, follow_symlinks=False)
        else:
            if not said:
                building()  # pruned while this waited for the lock
            # Straight to the cache entry, never renamed: nix's own GC root points at this path.
            nix_build(nix, snap.path, link, deadline - time.monotonic(), cancelled)
            out = _ready(link)
            if not out:
                if link.is_symlink():
                    link.unlink()  # not a build worth keeping a GC root for
                raise Unusable("its build has no bin/agent-bus")
        use = _lock(top / f".{head}.use", fcntl.LOCK_SH, 10, cancelled, "a prune of it")
    finally:
        os.close(fd)
    prune(keep=head)
    return out, use


def nix_build(nix: str, src: str, out_link: Path, timeout: float, cancelled: Callable[[], bool]) -> None:
    """``nix build`` the flake at ``src`` (never writing its lock file) to ``out_link``, in
    its own process group, stopped on ``timeout`` or ``cancelled()``.  Raises Unusable.

    Only the package's ``out`` output (#185): one built with several outputs to install
    (``meta.outputsToInstall``) would also get suffixed links (``out_link-dist``), GC roots
    the cache's entry, refresh and prune know nothing about."""
    if timeout <= 0:
        raise Unusable("there was no time left to build it")
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen([nix, "build", "--no-write-lock-file", "--no-update-lock-file",
                                 "--out-link", str(out_link), f"path:{src}#default^out"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                start_new_session=True)
        end = time.monotonic() + timeout
        why = None
        while proc.poll() is None:
            if cancelled():
                why = "the review was cancelled"
            elif time.monotonic() >= end:
                why = f"its build took over {int(timeout)} s"
            if why:
                stop(proc)
                raise Unusable(why)
            time.sleep(0.5)
        if proc.returncode != 0:
            err.seek(0)
            raise Unusable(f"its build failed ({error_line(err.read()[-65536:])})")


def stop(proc: subprocess.Popen, grace: float = 10) -> None:
    """SIGTERM ``proc``'s process group, then SIGKILL it after ``grace`` seconds."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(wait)
            return
        except subprocess.TimeoutExpired:
            continue


def error_line(data: bytes) -> str:
    """What nix said went wrong: its first ``error:`` line (the rest is the builder's log
    tail and where the full log is), else its last line."""
    for ln in data.decode("utf-8", "replace").splitlines():
        if ln.strip().startswith("error:"):
            return last_line(ln.encode())
    return last_line(data)


def last_line(data: bytes) -> str:
    """The last non-empty line of ``data``, shortened: what a failed process said last."""
    lines = [ln.strip() for ln in data.decode("utf-8", "replace").splitlines() if ln.strip()]
    text = lines[-1] if lines else "no output"
    return text if len(text) <= 300 else text[:297] + "..."


def prune(keep: str) -> None:
    """Drop the cache entries (GC roots) of head builds unused for KEEP_S, except ``keep``
    and any being built or used right now (their locks are held).  Best effort."""
    top = cache_dir()
    try:
        entries = [p for p in top.iterdir() if not p.name.startswith(".") and p.name != keep]
    except OSError:
        return
    for p in entries:
        fds = []
        try:
            for kind in ("lock", "use"):
                fds.append(os.open(top / f".{p.name}.{kind}", os.O_RDWR | os.O_CREAT, 0o600))
                fcntl.flock(fds[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Checked under the locks: a cache hit refreshes it under the build lock.
            if p.is_symlink() and time.time() - p.lstat().st_mtime >= KEEP_S:
                p.unlink()
        except OSError:
            pass
        finally:
            for fd in fds:
                os.close(fd)


# ------------------------------------------------------------ handing the job over


def child_env(handoff: str | None = None, adds: set[str] | None = None) -> dict[str, str]:
    """The head build's worker's environment: the caller's PATH from before this build's
    Nix wrapper (the head's wrapper adds its own), the installed build for anything it
    starts (a waiter, a relaunched job), the hand-off ("<job> <owner> <head>") and the
    names of what its schema adds (``check_live``)."""
    from .mcp_shim import without_wrapper_dirs
    env = dict(os.environ)
    caller = env.get("AGENT_BUS_CALLER_PATH")
    # Stripped either way: a worker spawned from a wrapped agent-bus records an already
    # wrapped PATH as its caller's.
    env["PATH"] = without_wrapper_dirs(caller if caller is not None else env.get("PATH", ""),
                                       cfg.wrapper_path_dirs())
    me = cfg.self_command()
    if len(me) != 1:
        raise Unusable("the installed agent-bus isn't one executable the head's worker could start "
                       "things with")
    env["AGENT_BUS_BIN"] = me[0]
    env.pop(ENV, None)
    env.pop(ADDS_ENV, None)
    if handoff:
        env[ENV] = handoff
    if adds:
        env[ADDS_ENV] = " ".join(sorted(adds))
    return env


def probe(out: str, needs: tuple[str, ...] = ()) -> None:
    """Raise Unusable unless the build at ``out`` speaks hand-off ``PROTOCOL`` and names each
    of the features in ``needs`` (see FEATURES)."""
    cfg.state_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        res = subprocess.run([os.path.join(out, "bin", "agent-bus"), "self-host-info"],
                             env=child_env(), stdin=subprocess.DEVNULL,
                             capture_output=True, timeout=PROBE_TIMEOUT_S, cwd=str(cfg.state_dir()))
    except subprocess.TimeoutExpired:
        raise Unusable(f"its `agent-bus self-host-info` took over {PROBE_TIMEOUT_S} s") from None
    except OSError as e:
        raise Unusable(f"its agent-bus could not be started ({e})") from None
    try:
        got = json.loads(res.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        protocol = got.get("protocol")
        if res.returncode != 0:
            raise ValueError(res.returncode)
    except (ValueError, IndexError, AttributeError):
        raise Unusable("it doesn't speak the hand-off protocol (its `agent-bus self-host-info` failed: "
                       f"{last_line(res.stderr[-8192:] or res.stdout[-8192:])})") from None
    if protocol != PROTOCOL:
        raise Unusable(f"it speaks hand-off protocol {protocol!r}, not {PROTOCOL}")
    has = got.get("features")
    missing = [n for n in needs if not (isinstance(has, list) and n in has)]
    if missing:
        raise Unusable(f"its worker doesn't handle {', '.join(missing)}, which this review uses")


def take_handoff(job_id: str) -> tuple[str, str] | None:
    """The (lease owner, head commit) this process was handed ``job_id`` with, if any.  The
    variable is removed, so nothing this worker starts sees it."""
    raw = os.environ.pop(ENV, None)
    parts = (raw or "").split()
    if len(parts) != 3 or parts[0] != job_id:
        return None
    return parts[1], parts[2]


def info() -> str:
    return json.dumps({"protocol": PROTOCOL, "features": list(FEATURES)})
