#!/usr/bin/env python3
"""Has a Codex release changed the source the cloud-config allowlist rests on (#32, #331)?

The launch gate trusts a Codex sign-in to rule out workspace-managed cloud config only for the
builds in ``doctor.CODEX_CLOUD_VERIFIED``, each read in its source.  This script makes the next
reading start from a diff: given a codex version (default: the one agent-bus's codex participant
runs), it finds that release's commit on github.com/openai/codex (tag ``rust-v<version>``; an
annotated tag is taken at the commit it points at, #332) and compares, by their git blob ids in
the two commits' trees, the files in ``doctor.CODEX_CLOUD_SOURCES`` and every other non-test
source file under ``WATCHED`` with the newest verified build's.  A file that differs is fetched
at both commits, checked against its blob id (a truncated download is never compared), and
diffed.  The verdict:

- unchanged (exit 0): every one of those files is identical, so the reading carries over to
  them (a release can still reach the loader from somewhere else: skim the compare link);
- changed (exit 1): the diff of each file that changed, and any name the reasoning cites that
  is gone, to read against the reasoning in doctor.py before adding the build;
- couldn't check (exit 2): the version, a tag, a tree or a changed file couldn't be had.

It never edits the allowlist: it prints the line to add and the checks still to run before that
line is accepted (the release probe and ``doctor --live``).  Network: ``git ls-remote``, two
anonymous GitHub API tree reads and fetches from raw.githubusercontent.com.  Plain ``python3``, no Nix, standard library only.

    python3 docs/probes/codex_upgrade_check.py [--version 0.177.3] [--against 0.175.0] [--stat]
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_bus import doctor  # noqa: E402

UPSTREAM = "https://github.com/openai/codex"
TREE = "https://api.github.com/repos/openai/codex/git/trees/{commit}?recursive=1"
RAW = "https://raw.githubusercontent.com/openai/codex/{commit}/codex-rs/{path}"
COMPARE = "https://github.com/openai/codex/compare/{old}...{new}"
# Directories (under codex-rs/) whose every other non-test source file is compared too: a new or
# changed file there can feed the cloud loader or the sign-in without touching a listed one.
WATCHED = ("cloud-config/src/", "login/src/auth/")
UNCHANGED, CHANGED, UNCHECKED = 0, 1, 2
VERDICT = {UNCHANGED: "unchanged", CHANGED: "changed", UNCHECKED: "couldn't check"}
MAX_FILE, MAX_TREE = 4 * 1024 * 1024, 64 * 1024 * 1024
UA = {"User-Agent": "agent-bus-codex-upgrade-check"}
_VERSION = re.compile(r"(?:codex-cli\s+|rust-v)?(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)")
_ENTRY = re.compile(r"openai/codex@([0-9a-f]{40}) \(tag (rust-v\S+)\)")
_SHA = re.compile(r"[0-9a-f]{40}")
# Upstream text is printed with terminal control characters (tabs aside) replaced.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def version_number(text: str) -> str | None:
    """``0.177.3`` from "codex-cli 0.177.3", "rust-v0.177.3" or "0.177.3"; None otherwise."""
    m = _VERSION.fullmatch(text.strip())
    return m.group(1) if m else None


def _key(number: str) -> tuple:
    core, _, pre = number.partition("-")
    # A release sorts after its own prereleases.
    return (*(int(x) for x in core.split(".")), not pre, pre)


def verified_entries(verified: dict[str, str]) -> dict[str, tuple[str, str, str]]:
    """version number -> (version number, commit, tag) for each entry that names both."""
    entries = {}
    for line, source in verified.items():
        number, m = version_number(line), _ENTRY.fullmatch(source)
        if number and m:
            entries[number] = (number, m.group(1), m.group(2))
    return entries


def baseline(verified: dict[str, str], against: str | None = None) -> tuple[str, str, str]:
    """(version number, commit, tag) of the verified build to compare with: ``against``, else
    the newest.  ValueError when there is none, or its entry doesn't name a commit and tag."""
    entries = verified_entries(verified)
    if against is not None:
        number = version_number(against)
        if number not in entries:
            raise ValueError(f"{against!r} isn't in doctor.CODEX_CLOUD_VERIFIED with a commit and tag")
        return entries[number]
    if not entries:
        raise ValueError("doctor.CODEX_CLOUD_VERIFIED has no entry with a commit and tag")
    return entries[max(entries, key=_key)]


def parse_ls_remote(text: str, tag: str) -> str | None:
    """The commit ``tag`` names in `git ls-remote` output: an annotated tag's peeled (``^{}``)
    line, else a lightweight tag's own line (#332: a tag object's id isn't a commit)."""
    refs = {}
    for line in text.splitlines():
        sha, _, ref = line.partition("\t")
        if _SHA.fullmatch(sha):
            refs[ref.strip()] = sha
    return refs.get(f"refs/tags/{tag}^{{}}") or refs.get(f"refs/tags/{tag}")


def resolve_tag(tag: str) -> str:
    """The commit ``tag`` points at upstream.  RuntimeError when it can't be found."""
    try:
        out = subprocess.run(["git", "ls-remote", UPSTREAM, f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"],
                             capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                             env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"git ls-remote {UPSTREAM} failed ({type(e).__name__})") from None
    if out.returncode != 0:
        raise RuntimeError(f"git ls-remote {UPSTREAM} exited {out.returncode}")
    commit = parse_ls_remote(out.stdout, tag)
    if commit is None:
        raise RuntimeError(f"no tag {tag} on {UPSTREAM}")
    return commit


def _get(url: str, cap: int) -> bytes | None:
    """The whole body at ``url``; None for a 404.  RuntimeError for anything else, a body over
    ``cap`` or one shorter than its Content-Length included."""
    # Anonymous: no credential to follow a redirect anywhere.
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read(cap + 1)
            length = r.headers.get("Content-Length")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise RuntimeError(f"HTTP {e.code}") from None
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        raise RuntimeError(type(e).__name__) from None
    if len(data) > cap:
        raise RuntimeError(f"over {cap} bytes")
    if length is not None and length.isdigit() and int(length) != len(data):
        raise RuntimeError(f"incomplete: {len(data)} of {length} bytes")
    return data


def tree(commit: str) -> dict[str, str]:
    """codex-rs/'s files at ``commit``: path under codex-rs/ -> git blob id.  RuntimeError
    when the tree can't be had whole."""
    data = _get(TREE.format(commit=commit), MAX_TREE)
    if data is None:
        raise RuntimeError(f"no commit {commit} on {UPSTREAM}")
    try:
        body = json.loads(data)
        if body.get("truncated"):
            raise RuntimeError(f"the tree of {commit[:12]} is truncated")
        return {e["path"][len("codex-rs/"):]: e["sha"] for e in body["tree"]
                if e.get("type") == "blob" and e["path"].startswith("codex-rs/")}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise RuntimeError(f"the tree of {commit[:12]} isn't one GitHub's API would give") from None


def blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def fetch(commit: str, path: str, blob: str) -> str:
    """codex-rs/``path`` at ``commit``, which must hash to ``blob``.  RuntimeError otherwise."""
    data = _get(RAW.format(commit=commit, path=path), MAX_FILE)
    if data is None:
        raise RuntimeError("not found")
    if blob_id(data) != blob:
        raise RuntimeError("its content doesn't match its blob id (truncated or altered)")
    try:
        return data.decode()
    except UnicodeDecodeError:
        raise RuntimeError("not UTF-8") from None


def _paths(entry) -> tuple[str, ...]:
    """A source's paths, newest first: a moved file keeps its earlier paths after its current one."""
    return (entry,) if isinstance(entry, str) else tuple(entry)


def _first(paths: tuple[str, ...], files: dict[str, str]) -> str | None:
    return next((p for p in paths if p in files), None)


def _watched_extras(sources, old: dict[str, str], new: dict[str, str]) -> list:
    listed = {p for entry, _why, _anchors in sources for p in _paths(entry)}
    out = []
    for p in sorted(set(old) | set(new)):
        if (p.startswith(WATCHED) and p.endswith(".rs") and not p.endswith("_tests.rs") and p not in listed
                and old.get(p) != new.get(p)):
            out.append(((p,), "not in CODEX_CLOUD_SOURCES: in a watched directory", ()))
    return out


def compare(sources, old_commit: str, old_tree: dict[str, str], new_commit: str, new_tree: dict[str, str],
            get=fetch) -> list[dict]:
    """One result per source file, then per other changed file under WATCHED: {"path" (a moved
    file's as "old -> new"), "why", "state": unchanged | changed | added | removed | unfetched,
    "missing": cited names absent at the new commit, "diff": unified diff lines, "error"}."""
    results = []
    todo = [(*s, True) for s in sources] + [(*s, False) for s in _watched_extras(sources, old_tree, new_tree)]
    for entry, why, anchors, listed in todo:
        paths = _paths(entry)
        op, np = _first(paths, old_tree), _first(paths, new_tree)
        label = (np or paths[0]) if op is None else op if np in (None, op) else f"{op} -> {np}"
        res = {"path": label, "why": why, "missing": [], "diff": [], "error": None}
        results.append(res)
        if op is None and listed:
            res.update(state="unfetched", error=f"not at the verified commit {old_commit[:12]}")
            continue
        if np is None:
            res.update(state="removed", missing=list(anchors))
            continue
        if op is not None and old_tree[op] == new_tree[np]:
            res["state"] = "unchanged"
            continue
        try:
            old = get(old_commit, op, old_tree[op]) if op is not None else ""
            new = get(new_commit, np, new_tree[np])
        except RuntimeError as e:
            res.update(state="unfetched", error=str(e))
            continue
        res["state"] = "changed" if op is not None else "added"
        res["missing"] = [a for a in anchors if a in old and a not in new]
        res["diff"] = list(difflib.unified_diff(old.splitlines(), new.splitlines(),
                                                f"a/codex-rs/{op}" if op else "/dev/null", f"b/codex-rs/{np}",
                                                lineterm=""))
    return results


def verdict(results: list[dict]) -> int:
    if any(r["state"] == "unfetched" for r in results):
        return UNCHECKED
    return CHANGED if any(r["state"] != "unchanged" for r in results) else UNCHANGED


def installed_version() -> tuple[str | None, str]:
    """(the `--version` line of the codex agent-bus's codex participant runs, or None; what was
    run or why not).  Like doctor, it isn't run when where it's found can depend on the
    directory (a relative command, or a relative or empty PATH entry): a turn's is found from its
    checkout, which may hold another one."""
    from agent_bus import config as cfg, peers
    try:
        command = cfg.Config.load().peer_command("codex")
    except Exception:  # no config, or no codex participant: the default command
        command = "codex"
    if os.sep in command:
        relative = not os.path.isabs(command)
    else:
        relative = any(not os.path.isabs(d) for d in os.environ.get("PATH", os.defpath).split(os.pathsep))
    if relative:
        return None, f"where {command!r} is found depends on the directory, so a turn may run another"
    found = peers.cli_identity(command, "/")
    if found is None:
        return None, f"{command!r} isn't found"
    return peers.probe_version(found[0], "/"), found[0]


def _stat(r: dict) -> str:
    if r["state"] not in ("changed", "added"):
        return r["state"] + (f": {r['error']}" if r["error"] else "")
    plus = sum(1 for x in r["diff"] if x.startswith("+") and not x.startswith("+++"))
    minus = sum(1 for x in r["diff"] if x.startswith("-") and not x.startswith("---"))
    return f"{r['state']} (+{plus} -{minus})"


def report(results: list[dict], number: str, commit: str, base: tuple[str, str, str], stat: bool) -> int:
    code = verdict(results)
    tag = f"rust-v{number}"
    print(f"codex {number}: {tag} -> {commit}")
    print(f"against verified codex {base[0]}: {base[2]} -> {base[1]}")
    print()
    width = max(len(r["path"]) for r in results)
    for r in results:
        print(f"  {r['path']:<{width}}  {_stat(r)}  [{r['why']}]")
        for a in r["missing"]:
            print(f"  {'':<{width}}  ! no longer has {a!r}, which doctor's reasoning cites")
    if not stat:
        for r in results:
            if r["diff"]:
                print()
                print("\n".join(_CONTROL.sub("?", x) for x in r["diff"]))
    print()
    print(f"Verdict: {VERDICT[code]}.")
    print(f"All changes: {COMPARE.format(old=base[1], new=commit)}")
    line = f'    "codex-cli {number}": "openai/codex@{commit} (tag {tag})",'
    if code == UNCHECKED:
        print("Nothing can be concluded: fix what couldn't be had (or doctor.CODEX_CLOUD_SOURCES) and rerun.")
        return code
    if code == CHANGED:
        print("Read the diff above against the reasoning on doctor.CODEX_CLOUD_VERIFIED (src/agent_bus/doctor.py).")
        print("A moved or removed file: add its new path first in its CODEX_CLOUD_SOURCES entry, keeping the old.")
        print("Only if the reasoning still holds (updated with the code it cites),")
    else:
        print("The reading of the verified build carries over to these files; skim the compare link above for")
        print("any other way into the cloud loader or the sign-in.  Then")
    print("add this line to doctor.CODEX_CLOUD_VERIFIED in a PR (this script never edits it):")
    print(line)
    print(f"and with codex {number} first on PATH (installed or a candidate binary), run with that PR's build,")
    print("keeping both outputs in the PR:")
    print("    python3 docs/probes/codex_commands_probe.py")
    print("    nix run path:. -- doctor --live --agent codex")
    print(f"Both outputs must name codex-cli {number} and its executable: with peers.codex.command set, PATH")
    print("doesn't pick the codex they run (see README: Upgrading Codex).  The entry is accepted only if both pass.")
    return code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--version", help="the codex version to check, e.g. 0.177.3 (default: the installed one)")
    ap.add_argument("--against", help="the verified version to compare with (default: the newest)")
    ap.add_argument("--stat", action="store_true", help="list the files' states without the diffs")
    args = ap.parse_args(argv)
    try:
        base = baseline(doctor.CODEX_CLOUD_VERIFIED, args.against)
    except ValueError as e:
        print(f"Verdict: couldn't check. {e}")
        return UNCHECKED
    given = args.version
    if given is None:
        given, how = installed_version()
        if given is None:
            print(f"Verdict: couldn't check. No installed codex version: {how}; pass --version.")
            return UNCHECKED
        print(f"installed: {how}: {given}")
    number = version_number(given)
    if number is None:
        print(f"Verdict: couldn't check. Not a codex version: {given!r}")
        return UNCHECKED
    known = verified_entries(doctor.CODEX_CLOUD_VERIFIED).get(number)
    try:
        if known is not None and args.against is None:
            # Already verified: only check that its tag still names the commit that was read.
            if resolve_tag(known[2]) != known[1]:
                print(f"Verdict: couldn't check. {known[2]} no longer points at the verified commit {known[1]}")
                return UNCHECKED
            print(f"codex {number} is already in doctor.CODEX_CLOUD_VERIFIED ({known[2]} -> {known[1]}): "
                  "nothing to check.")
            return UNCHANGED
        # #332: check the verified pin is still what its tag names, so the baseline is the release.
        if resolve_tag(base[2]) != base[1]:
            print(f"Verdict: couldn't check. {base[2]} no longer points at the verified commit {base[1]}")
            return UNCHECKED
        commit = resolve_tag(f"rust-v{number}")
        old_tree, new_tree = tree(base[1]), tree(commit)
    except RuntimeError as e:
        print(f"Verdict: couldn't check. {e}")
        return UNCHECKED
    results = compare(doctor.CODEX_CLOUD_SOURCES, base[1], old_tree, commit, new_tree, get=fetch)
    return report(results, number, commit, base, args.stat)


if __name__ == "__main__":
    sys.exit(main())
