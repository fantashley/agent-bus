"""#445: a repo's ``review_deps`` names ignored directories of installed dependencies (node_modules)
that a review turn running commands may read: a filtered copy in the job's read slot, linked into its
copy of the head, only when what is installed matches the head's lockfile (deps.py, t-4a3c70)."""
import json
import os
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

from agent_bus import broker, deps, headbuild, peers, prompts, snapshot
from agent_bus import config as cfg
from agent_bus.db import HUMAN
from agent_bus.service import Service
from agent_bus.worker import Worker

from test_agy_commands_17 import live, offline
from test_agy_commands_17 import run_review as run_agy
from test_peer_commands import flag_values, filesystem, opt_in, run_review
from test_read_repos import calls, set_repos
from test_review_path_307 import flat
from test_review_rounds import git_repo

NODE = {"dir": "node_modules", "lockfile": "package-lock.json"}
FOO = {"version": "1.0.0", "resolved": "https://r/foo.tgz", "integrity": "sha512-foo"}
LOCK = {"": {"name": "app", "workspaces": ["packages/*"]}, "packages/a": {"name": "@o/a", "version": "1.0.0"},
        "node_modules/foo": FOO, "node_modules/@o/a": {"resolved": "packages/a", "link": True},
        "node_modules/@x/y": {"version": "2.0.0", "resolved": "https://r/y.tgz", "integrity": "sha512-y"},
        "node_modules/other-os": {"version": "1.0.0", "integrity": "sha512-o", "optional": True}}


def lock(packages) -> bytes:
    return json.dumps({"lockfileVersion": 3, "packages": packages}).encode()


def installed(packages) -> bytes:
    return lock({k: v for k, v in packages.items() if k and not v.get("optional")})


def write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    return path


def install(repo, packages=LOCK):
    """What npm leaves in a checkout with a workspace package: node_modules, its record, links."""
    nm = repo / "node_modules"
    write(nm / ".package-lock.json", installed(packages))
    for name, version in (("foo", FOO["version"]), ("@x/y", "2.0.0")):
        write(nm / name / "package.json", json.dumps({"name": name, "version": version}))
    write(nm / "foo" / "index.js", "module.exports = 'installed'\n")
    write(nm / "foo" / "cli.js", "#!/bin/sh\n").chmod(0o755)
    write(nm / "@x" / "y" / "y.js", "y\n")
    (nm / "@o").mkdir()
    (nm / "@o" / "a").symlink_to("../../packages/a")
    (nm / ".bin").mkdir()
    (nm / ".bin" / "foo").symlink_to("../foo/cli.js")
    return nm


@pytest.fixture
def tree(env):
    """(checkout, the head's files, a read slot): the head as its snapshot has it."""
    repo, head = env["repo"], env["tmp"] / "head"
    for top, code in ((repo, "live"), (head, "head")):
        write(top / "package-lock.json", lock(LOCK))
        write(top / "packages" / "a" / "index.js", f"{code}\n")
    install(repo)
    slot = snapshot.take_slot()
    yield repo, head, slot
    snapshot.give_slot(slot)
    assert os.listdir(slot.path) == []  # its read-only directories go too


def publish(tree, *wanted, masked=()):
    repo, head, slot = tree
    out = deps.publish(slot, stage(), str(repo), str(head), list(wanted or [NODE]), list(masked))
    assert not stage().exists()
    return out


def stage():
    return snapshot.root() / "t-x" / ".deps-1"


def copy_of(tree, env, given):
    dest = env["tmp"] / "copy"
    snapshot.copy_writable(tree[1], dest)
    deps.link_into(str(dest), given)
    return dest


# ---------------------------------------------------------------- the config


def test_it_is_off_by_default_needs_peer_commands_and_is_inherited(env):
    repo = str(env["repo"])
    assert cfg.Config.load().review_deps(repo) == [] and not cfg.Config.load().uses_review_deps()
    set_repos(env, [{"path": repo, "review_deps": [NODE]}])
    assert cfg.Config.load().review_deps(repo) == [] and cfg.Config.load().uses_review_deps()
    parent = {"path": str(env["tmp"]), "peer_commands": True, "review_deps": [NODE]}
    set_repos(env, [parent, repo])
    assert cfg.Config.load().review_deps(repo) == [NODE]
    set_repos(env, [parent, {"path": repo, "review_deps": []}])
    assert cfg.Config.load().review_deps(repo) == []
    assert "review_deps" in headbuild.FEATURES  # a head's build that can't load the key isn't used


@pytest.mark.parametrize("value", [
    "node_modules", ["node_modules"], [{"dir": "node_modules"}], [{**NODE, "more": 1}], [{**NODE, "dir": "/abs"}],
    [{**NODE, "dir": "../x"}], [{**NODE, "dir": "a//b"}], [{**NODE, "dir": ""}], [{**NODE, "dir": "a\nb"}],
    [{**NODE, "dir": ".git/x"}], [{**NODE, "lockfile": "./x"}], [NODE, NODE], [NODE, {**NODE, "dir": "node_modules/a"}],
    [{**NODE, "dir": f"d{i}"} for i in range(cfg.REVIEW_DEPS_MAX + 1)],
])
def test_a_malformed_setting_is_refused_when_the_config_loads(env, value):
    set_repos(env, [{"path": str(env["repo"]), "peer_commands": True, "review_deps": value}])
    with pytest.raises(ValueError, match="review_deps"):
        cfg.Config.load()


# ---------------------------------------------------------------- the copy


def test_the_copy_has_the_packages_read_only_and_the_heads_own_workspace_code(tree, env):
    write(tree[0] / "node_modules" / ".vite-temp" / "vite.config.ts.timestamp-1.mjs")
    [d] = publish(tree)
    assert d.checked == "npm" and d.path == f"{tree[2].path}/d/node_modules" and (d.left_out, d.links_out) == (0, 0)
    copy = copy_of(tree, env, [d])
    nm = copy / "node_modules"
    assert (nm / "foo" / "index.js").read_text() == "module.exports = 'installed'\n"
    assert os.path.realpath(nm / "foo") == f"{d.path}/foo"  # where Node looks foo's own requires up
    assert not os.access(nm / "foo", os.W_OK) and not os.access(nm / "foo" / "index.js", os.W_OK)
    assert os.access(nm / ".bin" / "foo", os.X_OK) and (nm / "@x" / "y" / "y.js").read_text() == "y\n"
    # The workspace package is the head's, not the live checkout's.
    assert (nm / "@o" / "a" / "index.js").read_text() == "head\n"
    write(nm / ".cache" / "x")  # a tool's cache, in the writable copy only
    write(nm / ".vite-temp" / "vite.config.ts.timestamp-2.mjs")  # though the checkout has one (#468)
    assert not os.path.exists(f"{d.path}/.cache") and not (tree[0] / "node_modules" / ".cache").exists()
    # A search of the copy doesn't go into them.
    # An installed package that requires the workspace's own isn't served one: the prompt says so.
    assert not os.path.lexists(f"{d.path}/@o/a") and d.workspace == [("@o/a", "packages/a")]
    assert "installed" not in subprocess.run(["grep", "-r", "installed", "."], cwd=copy, capture_output=True,
                                             text=True).stdout
    assert snapshot.remove(copy) and os.path.exists(f"{d.path}/foo/index.js")  # the links, not the slot


def test_secrets_caches_tool_configuration_and_escaping_links_are_left_out(tree, env):
    nm = tree[0] / "node_modules"
    outside = write(env["tmp"] / "outside" / "secret.txt", "s3cret")
    write(tree[0] / ".env", "s3cret")  # untracked in the checkout, not in the head
    for rel in ("foo/.env", "foo/.env.local", ".npmrc", "foo/id_rsa", "foo/.claude/settings.json", "foo/AGENTS.md",
                "foo/.git/config"):
        write(nm / rel, "s3cret")
    write(nm / "foo" / "tls.pem", "-----BEGIN RSA PRIVATE KEY-----\ns3cret\n")
    write(nm / "foo" / "ca.pem", "-----BEGIN CERTIFICATE-----\n")
    write(nm / ".cache" / "c.js", "s3cret")
    os.mkfifo(nm / "foo" / "pipe")
    for name, to in (("out", str(outside.parent)), ("env", "../.env"), ("gone", "nowhere"), ("foo/deep", "../../.env"),
                     ("foo/env", ".env"), ("abs", str(nm / "foo")), ("top", "..")):
        (nm / name).symlink_to(to)
    for top in tree[:2]:  # no install record, which would already refuse a package link it doesn't list
        write(top / "yarn.lock", "y")
    [d] = publish(tree, {"dir": "node_modules", "lockfile": "yarn.lock"})
    assert d.path and d.left_out == 9 and d.links_out == 6
    copy = copy_of(tree, env, [d])
    for top in (d.path, copy):
        assert subprocess.run(["grep", "-rl", "s3cret", str(top)], capture_output=True, text=True).stdout == ""
    here = copy / "node_modules"
    assert (here / "foo" / "ca.pem").exists() and not (here / "foo" / "tls.pem").exists()
    assert os.readlink(f"{d.path}/abs") == "foo"  # an absolute link inside, made relative
    assert not any(os.path.lexists(here / n) for n in ("out", "env", "gone", "top", "foo/deep", "foo/env", "foo/pipe"))


def test_a_pnpm_monorepo_with_nested_installs(tree, env):
    repo, head, _ = tree
    shutil.rmtree(repo / "node_modules")
    for top in (repo, head):
        write(top / "pnpm-lock.yaml", "lockfileVersion: '9.0'\n")
    write(repo / "node_modules" / ".pnpm" / "lock.yaml", "lockfileVersion: '9.0'\r\n")
    write(repo / "node_modules" / ".pnpm" / "foo@1" / "node_modules" / "foo" / "i.js", "foo\n")
    (repo / "packages" / "a" / "node_modules").mkdir()
    (repo / "packages" / "a" / "node_modules" / "foo").symlink_to("../../../node_modules/.pnpm/foo@1/node_modules/foo")
    a, b = {"dir": "packages/a/node_modules", "lockfile": "pnpm-lock.yaml"}, {**NODE, "lockfile": "pnpm-lock.yaml"}
    got = publish(tree, a, b)
    assert all(d.path and d.checked == "pnpm" for d in got)
    copy = copy_of(tree, env, got)
    assert (copy / "packages" / "a" / "node_modules" / "foo" / "i.js").read_text() == "foo\n"
    write(repo / "node_modules" / ".pnpm" / "lock.yaml", "lockfileVersion: '6.0'\n")
    snapshot._empty(tree[2].path)
    assert ["pnpm's install record differs" in d.reason for d in publish(tree, a, b)] == [True, True]


PNPM = {"lockfile": "pnpm-lock.yaml"}
STORE = "node_modules/.pnpm"


@pytest.fixture
def monorepo(tree):
    """``tree`` installed by pnpm: the root uses root-dep; packages a (foo, which needs bar and the
    undeclared ghost and near) and b (bar, big); each package a directory of the store."""
    repo, head, _ = tree
    shutil.rmtree(repo / "node_modules")
    for top in (repo, head):
        write(top / "pnpm-lock.yaml", "l")
        write(top / "packages" / "b" / "index.js", "b")
    write(repo / STORE / "lock.yaml", "l")
    needs = {"foo": ["bar", "@s/deep"], "bar": ["near"], "near": ["foo"], "@s/deep": [], "big": ["bar"], "ghost": [],
             "root-dep": []}
    at = {n: f"{STORE}/{n.replace('/', '+')}@1/node_modules" for n in needs}

    def link(where, name):
        where = repo / where / name
        where.parent.mkdir(parents=True, exist_ok=True)
        where.symlink_to(os.path.relpath(repo / at[name] / name, where.parent))
    for name, uses in needs.items():
        write(repo / at[name] / name / "i.js", name)
        for n in uses:
            link(at[name], n)
        link(f"{STORE}/node_modules", name)
    for i in range(20):
        write(repo / at["big"] / "big" / f"{i}.js")
    link("node_modules", "root-dep")
    link("packages/a/node_modules", "foo")
    link("packages/b/node_modules", "bar")
    link("packages/b/node_modules", "big")
    return {k: {"dir": d, **PNPM} for k, d in (("root", "node_modules"), ("a", "packages/a/node_modules"),
                                               ("b", "packages/b/node_modules"))}


def in_store(tree):
    return sorted(n for n in os.listdir(f"{tree[2].path}/d/{STORE}") if n != "node_modules")


def test_of_pnpms_store_only_what_a_directory_leads_to_is_copied(tree, env, monorepo):
    """#469: naming one package's node_modules is enough for it, and brings nothing of the others'."""
    [a] = got = publish(tree, monorepo["a"])
    assert a.checked == "pnpm" and a.links_out == 0 and in_store(tree) == ["@s+deep@1", "bar@1", "foo@1", "near@1"]
    copy = copy_of(tree, env, got)
    foo = copy / "packages" / "a" / "node_modules" / "foo"
    beside = os.path.dirname(os.path.realpath(foo))  # where Node looks up what foo requires
    assert (foo / "i.js").read_text() == "foo" and open(f"{beside}/bar/i.js").read() == "bar"
    assert open(f"{beside}/@s/deep/i.js").read() == "@s/deep"
    # What a package uses undeclared is found if something leads to it, and only then.
    hoisted = f"{tree[2].path}/d/{STORE}/node_modules"
    assert sorted(os.listdir(hoisted)) == ["@s", "bar", "foo", "near"] and open(f"{hoisted}/near/i.js").read() == "near"
    assert not os.path.lexists(copy / "node_modules")  # the store itself isn't in the copy
    assert not [p for p, _, _ in os.walk(f"{tree[2].path}/d") if os.stat(p).st_mode & 0o222]


def test_directories_share_what_they_lead_to(tree, env, monorepo):
    got = publish(tree, monorepo["root"], monorepo["b"], monorepo["a"])
    assert all(d.path for d in got) and in_store(tree) == ["@s+deep@1", "bar@1", "big@1", "foo@1", "near@1",
                                                           "root-dep@1"]
    copy = copy_of(tree, env, got)
    assert (copy / "node_modules" / "root-dep" / "i.js").read_text() == "root-dep"
    assert (copy / "packages" / "b" / "node_modules" / "big" / "0.js").exists()


@pytest.mark.parametrize("over", ["b", "root"])
def test_a_directory_over_the_cap_takes_only_its_own_packages_with_it(tree, env, monorepo, monkeypatch, over):
    if over == "root":  # the store lies in the directory that goes
        (tree[0] / "node_modules" / "big").symlink_to(".pnpm/big@1/node_modules/big")
    monkeypatch.setattr(deps, "MAX_ENTRIES", 40)
    a, gone, last = got = publish(tree, monorepo["a"], monorepo[over], monorepo["b" if over == "root" else "root"])
    assert a.path and gone.path is None and "cap of 40 files" in gone.reason
    assert (last.path is None) == (over == "root")
    assert in_store(tree) == ["@s+deep@1", "bar@1", "foo@1", "near@1"] + ["root-dep@1"] * (over == "b")
    copy = copy_of(tree, env, got)
    assert (copy / "packages" / "a" / "node_modules" / "foo" / "i.js").read_text() == "foo"
    assert not os.path.lexists(copy / gone.dir)


def test_a_store_package_that_changes_meanwhile_takes_only_those_that_lead_to_it(tree, monorepo, monkeypatch):
    orig = deps._Copy.tree

    def changing(self, d):
        out = orig(self, d)
        if d.dir == monorepo["b"]["dir"]:
            write(tree[0] / STORE / "big@1" / "node_modules" / "big" / "new.js")
        return out
    monkeypatch.setattr(deps._Copy, "tree", changing)
    a, b, root = publish(tree, monorepo["a"], monorepo["b"], monorepo["root"])
    assert a.path and root.path and b.reason == deps.CHANGED
    assert in_store(tree) == ["@s+deep@1", "bar@1", "foo@1", "near@1", "root-dep@1"]


@pytest.mark.parametrize("refused", ["masked", "in the store", "another lockfile"])
def test_a_refused_directory_takes_nothing_of_an_earlier_ones(tree, env, monorepo, refused):
    """codex-1 on PR #474: also when it holds the store."""
    masked, bad = [], monorepo["root"]
    if refused == "masked":
        masked = [str(write(tree[0] / "node_modules" / "private" / "x"))]
    elif refused == "in the store":
        bad = {"dir": f"{STORE}/foo@1/node_modules", **PNPM}
    else:
        for top in tree[:2]:
            write(top / "yarn.lock", "y")
        bad = {"dir": "node_modules", "lockfile": "yarn.lock"}
    a, gone = got = publish(tree, monorepo["a"], bad, masked=masked)
    assert a.path and gone.path is None and gone.reason
    foo = copy_of(tree, env, got) / "packages" / "a" / "node_modules" / "foo"
    assert (foo / "i.js").read_text() == "foo" and (foo / ".." / "bar" / "i.js").exists()
    if refused == "another lockfile":  # and the other way round
        snapshot._empty(tree[2].path)
        root, a = publish(tree, bad, monorepo["a"])
        assert root.path and "another lockfile" in a.reason and "foo@1" in in_store(tree)


def test_a_store_package_gone_meanwhile_is_missed_by_all_that_lead_to_it(tree, monorepo, monkeypatch):
    orig = deps._Copy.tree

    def moving(self, d):
        out = orig(self, d)
        if d.dir == monorepo["a"]["dir"]:
            (tree[0] / STORE / "bar@1").rename(tree[0] / STORE / "elsewhere")
        return out
    monkeypatch.setattr(deps._Copy, "tree", moving)
    a, b, root = publish(tree, monorepo["a"], monorepo["b"], monorepo["root"])
    assert a.reason == b.reason == deps.CHANGED and root.path and in_store(tree) == ["root-dep@1"]


def test_a_link_that_leads_elsewhere_meanwhile_is_a_change(tree, monorepo, monkeypatch):
    """codex-3 on PR #474: through an alias in neither the directory nor the package."""
    link, alias = tree[0] / "packages" / "a" / "node_modules" / "foo", tree[0] / STORE / "node_modules" / "foo"
    link.unlink()
    link.symlink_to(alias)
    orig = deps._Copy.tree

    def turning(self, d):
        out = orig(self, d)
        alias.unlink()
        alias.symlink_to(tree[0] / STORE / "big@1" / "node_modules" / "big")
        return out
    monkeypatch.setattr(deps._Copy, "tree", turning)
    assert publish(tree, monorepo["a"])[0].reason == deps.CHANGED


def test_every_entry_made_counts_towards_the_cap(tree, monorepo, monkeypatch):
    [a] = publish(tree, monorepo["a"])
    made = sum(len(dirs) + len(files) for _, dirs, files in os.walk(f"{tree[2].path}/d"))
    snapshot._empty(tree[2].path)
    monkeypatch.setattr(deps, "MAX_ENTRIES", made)
    assert a.path and publish(tree, monorepo["a"])[0].path
    assert os.path.isdir(f"{tree[2].path}/d/{STORE}/node_modules")
    snapshot._empty(tree[2].path)
    monkeypatch.setattr(deps, "MAX_ENTRIES", made - 1)  # no room for the hoisted links
    assert publish(tree, monorepo["a"])[0].path and not os.path.exists(f"{tree[2].path}/d/{STORE}/node_modules")


def test_a_directory_over_the_cap_says_so_wherever_it_stops(tree, env, monorepo, monkeypatch):
    """Wherever the copy stops (antigravity-1 on PR #474), and the next one has the room again."""
    write(tree[0] / "packages" / "small" / "node_modules" / "x.js")
    write(tree[1] / "packages" / "small" / "index.js")
    small = {"dir": "packages/small/node_modules", **PNPM}
    for cap in range(4, 60):
        monkeypatch.setattr(deps, "MAX_ENTRIES", cap)
        first, last = got = publish(tree, monorepo["root" if cap % 2 else "b"], small)
        assert first.path or last.path and f"cap of {cap} files" in first.reason, cap
        shutil.rmtree(copy_of(tree, env, got))
        snapshot._empty(tree[2].path)


@pytest.mark.parametrize("why", ["cap", "changed"])
def test_a_given_root_without_packages_of_its_own_stays(tree, env, monorepo, monkeypatch, why):
    """antigravity-2 on PR #474: it is empty but for the store, which another's failure empties."""
    link = tree[0] / "node_modules" / "root-dep"
    link.unlink()
    link.symlink_to(tree[0] / "packages" / "b")
    orig = deps._Copy.tree

    def changing(self, d):
        out = orig(self, d)
        if d.dir == monorepo["a"]["dir"]:
            write(tree[0] / STORE / "foo@1" / "node_modules" / "new")
        return out
    if why == "cap":
        monkeypatch.setattr(deps, "MAX_ENTRIES", 12)
    else:
        monkeypatch.setattr(deps._Copy, "tree", changing)
    root, a = got = publish(tree, monorepo["root"], monorepo["a"])
    assert root.path and a.path is None and ("cap" if why == "cap" else deps.CHANGED) in a.reason
    assert (copy_of(tree, env, got) / "node_modules" / "root-dep" / "index.js").read_text() == "b"


@pytest.mark.parametrize("inside", ["node_modules", "foo@1/node_modules"])
def test_a_directory_in_the_store_named_with_another_lockfile_harms_no_other(tree, env, monorepo, inside):
    for top in tree[:2]:
        write(top / "yarn.lock", "y")
    odd = {"dir": f"{STORE}/{inside}", "lockfile": "yarn.lock"}
    write(tree[1] / "node_modules" / ".pnpm" / "foo@1" / "keep")  # the head must have a directory for it
    for order in ([odd, monorepo["a"]], [monorepo["a"], odd]):
        got = {d.dir: d for d in publish(tree, *order)}
        a = got[monorepo["a"]["dir"]]
        assert a.path or "another lockfile" in a.reason
        if a.path:
            link = os.path.realpath(tree[2].path + "/d/packages/a/node_modules/foo/i.js")
            assert open(link).read() == "foo" and os.path.exists(os.path.dirname(link) + "/../bar/i.js")
        snapshot._empty(tree[2].path)


def test_what_a_shared_package_left_out_is_told_by_one_that_is_given(tree, monorepo, monkeypatch):
    write(tree[0] / STORE / "bar@1" / "node_modules" / "bar" / ".env", "s3cret")
    orig = deps._Copy.tree

    def changing(self, d):
        out = orig(self, d)
        if d.dir == monorepo["a"]["dir"]:
            write(tree[0] / "packages" / "a" / "node_modules" / "new")
        return out
    monkeypatch.setattr(deps._Copy, "tree", changing)
    a, b = publish(tree, monorepo["a"], monorepo["b"])
    assert a.path is None and b.path and b.left_out == 1


def test_what_is_never_shown_isnt_in_pnpms_store_either(tree, env, monorepo):
    foo = tree[0] / STORE / "foo@1" / "node_modules" / "foo"
    write(foo / ".env", "s3cret")
    (foo / "out").symlink_to(write(env["tmp"] / "outside" / "x"))
    (foo / "ws").symlink_to(tree[0] / "packages" / "b")
    [a] = publish(tree, monorepo["a"])
    assert a.path and a.left_out == 1 and a.links_out == 2 and a.workspace == []
    assert sorted(os.listdir(f"{tree[2].path}/d/{STORE}/foo@1/node_modules/foo")) == ["i.js"]
    snapshot._empty(tree[2].path)
    [a] = publish(tree, monorepo["a"], masked=[str(tree[0] / STORE / "foo@1")])
    assert "pnpm's store is in, or holds, a path commands can't read" in a.reason
    [inner] = publish(tree, {"dir": f"{STORE}/foo@1/node_modules", **PNPM})
    assert "it is in pnpm's own store" in inner.reason
    (tree[0] / STORE).rename(env["tmp"] / "store")
    (tree[0] / STORE).symlink_to(env["tmp"] / "store")
    assert "symlink" in publish(tree, monorepo["a"])[0].reason


@pytest.mark.parametrize("change, reason", [
    ({"node_modules/foo": {**FOO, "version": "0.9.0"}}, "1 packages differ and 0 are missing, e.g. node_modules/foo"),
    ({"node_modules/foo": {**FOO, "integrity": "sha512-z"}}, "1 packages differ"),
    ({"node_modules/extra": FOO}, "e.g. node_modules/extra"),
    ({"packages/a/node_modules/foo": FOO}, "e.g. packages/a/node_modules/foo"),  # a nested install counts
    ({"node_modules/foo": {k: v for k, v in FOO.items() if k != "integrity"}}, "1 packages differ"),
    ({"node_modules/other-os": LOCK["node_modules/other-os"]}, None),
    ({"packages/a": {"version": "9"}}, None),  # the repo's own version
])
def test_the_head_is_compared_with_what_npm_installed(tree, change, reason):
    packages = {k: v for k, v in {**LOCK, **change}.items() if v is not None}
    write(tree[0] / "node_modules" / ".package-lock.json", installed(packages))
    write(tree[0] / "package-lock.json", "the checkout's own lockfile doesn't matter")
    [d] = publish(tree)
    assert (reason in d.reason and d.path is None and os.listdir(f"{tree[2].path}") == []) if reason else d.path


def test_a_recorded_lockfile_governs_only_its_own_directory(tree):
    write(tree[1] / "apps" / "a" / "pnpm-lock.yaml", "x")
    [d] = publish(tree, {"dir": "node_modules", "lockfile": "apps/a/pnpm-lock.yaml"})
    assert d.reason == "apps/a/pnpm-lock.yaml isn't the lockfile of a directory outside its own"


def test_a_package_bundled_in_anothers_tarball_is_that_ones(tree):
    """#471: npm's record lists what a tarball bundles; its lockfile may list only the package itself."""
    nm = tree[0] / "node_modules"
    outer = {**FOO, "bundleDependencies": ["b"]}
    inner = {"node_modules/foo/node_modules/b": {"version": "3.0.0", "inBundle": True},
             # A bundled package's own dependency, nested or beside it, is named by nobody.
             "node_modules/foo/node_modules/b/node_modules/c": {"version": "4.0.0", "inBundle": True},
             "node_modules/foo/node_modules/@s/d": {"version": "5.0.0", "inBundle": True}}
    for k, v in inner.items():
        write(tree[0] / k / "package.json", json.dumps({"version": v["version"]}))

    def given(head=outer, record=outer, **more):
        write(tree[1] / "package-lock.json", lock({**LOCK, "node_modules/foo": head}))
        write(nm / ".package-lock.json", installed({**LOCK, "node_modules/foo": record, **inner, **more}))
        snapshot._empty(tree[2].path)
        return publish(tree)[0]

    d = given()
    assert d.checked == "npm" and os.path.exists(f"{d.path}/foo/node_modules/b/node_modules/c/package.json")
    # Each of these leaves the bundle without a package that vouches for it.
    assert "3 packages differ" in given(head=FOO, record=outer).reason  # the head's bundles nothing
    assert "4 packages differ" in given(record={**outer, "integrity": "sha512-other"}).reason
    no_sum = {k: v for k, v in outer.items() if k != "integrity"}
    assert "3 packages differ" in given(head=no_sum, record=no_sum).reason
    assert "1 packages differ" in given(**{"node_modules/z": {"version": "1", "inBundle": True}}).reason
    assert "1 packages differ" in given(**{"node_modules/foo/node_modules/z": {"version": "1"}}).reason
    # npm calls one inBundle that it fetched itself, too: nothing in the head's lockfile covers that.
    b = "node_modules/foo/node_modules/b"
    for own in ({"integrity": "sha512-b"}, {"resolved": "https://r/b.tgz"}):
        fetched = {**inner[b], **own}
        assert "2 packages differ" in given(**{b: fetched}).reason  # and the one nested in it
        assert "1 packages differ" in given(**{f"{b}/node_modules/c": {**fetched, "version": "4.0.0"}}).reason
    # What is there is still compared with the record.
    write(nm / "foo" / "node_modules" / "b" / "package.json", '{"version": "3.0.1"}')
    assert "isn't what is installed: 1 packages" in given().reason


def test_nothing_in_the_slot_is_writable(tree):
    publish(tree)
    assert not [p for p, _, _ in os.walk(f"{tree[2].path}/d") if os.stat(p).st_mode & 0o222]


def test_a_dev_dependency_that_is_optional_elsewhere_must_be_installed(tree):
    write(tree[1] / "package-lock.json", lock({**LOCK, "node_modules/z": {"version": "1.0.0", "devOptional": True}}))
    assert publish(tree)[0].missing == ("node_modules/z",)


def test_a_few_missing_packages_dont_keep_the_rest_out(tree):
    """#493: an older head lists a package the checkout has dropped since."""
    def given(**more):
        write(tree[1] / "package-lock.json", lock({**LOCK, **more}))
        snapshot._empty(tree[2].path)
        return publish(tree)[0]
    z = {"version": "1.0.0", "integrity": "sha512-z"}
    d = given(**{"node_modules/z": z, "node_modules/foo/node_modules/@s/y": z})
    assert d.path and d.checked == "npm" and not d.reason
    assert d.missing == ("node_modules/foo/node_modules/@s/y", "node_modules/z")
    assert os.path.exists(f"{d.path}/foo/package.json")
    assert given().missing == ()
    # A missing one whose importers would get another version from further up is no small gap.
    for k in ("node_modules/@x/y/node_modules/foo", "packages/a/node_modules/foo"):
        d = given(**{k: {**FOO, "version": "2.0.0"}})
        assert d.path is None and d.reason.endswith("isn't installed, and code would get node_modules/foo in its place")
        assert k in d.reason and os.listdir(tree[2].path) == []
    # Nothing is lost of one missing elsewhere under the same lockfile: the reviewer is told of it.
    assert given(**{"packages/a/node_modules/z": z}).missing == ("packages/a/node_modules/z",)
    # One that differs leaves it all out, as before, and so do many missing ones.
    assert "1 packages differ and 1 are missing" in given(**{"node_modules/z": z, "node_modules/foo": {**FOO, "version": "9"}}).reason
    many = {f"node_modules/m{i}": z for i in range(deps.MAX_MISSING + 1)}
    assert f"{len(many)} are missing" in given(**many).reason
    many.popitem()
    assert len(given(**many).missing) == deps.MAX_MISSING


@pytest.mark.parametrize("missing, other", [
    ("node_modules/bar/node_modules/@my-node_modules/foo", "node_modules/@my-node_modules/foo"),
    ("node_modules/a/node_modules/b/node_modules/c", "node_modules/a/node_modules/c"),
    ("app/web/node_modules/@s/x", "node_modules/@s/x"),
    ("node_modules/a/node_modules/@s/node_modules", "node_modules/@s/node_modules"),  # a package's own name
    ("node_modules/@s/node_modules", None),
    ("node_modules/x", None), ("node_modules/a/node_modules/x", None)])
def test_what_node_would_load_in_a_missing_packages_place(missing, other):
    near = {"node_modules", "node_modules/foo", "node_modules/a/x", "x", "a/node_modules/x"}
    assert deps.stand_in(missing, lambda p: p in near | {other}) == other


def test_a_missing_package_isnt_stood_in_for_by_another_lockfiles(tree, monkeypatch):
    """codex-2 on PR #497: the app's own install lacks foo 2, and the root's has foo 1 above it."""
    repo, head, slot = tree
    app = {"dir": "app/node_modules", "lockfile": "app/package-lock.json"}
    z = {"version": "1.0.0", "integrity": "sha512-z"}
    listed = {"": {"name": "app"}, "node_modules/z": z}
    write(repo / "app" / "node_modules" / ".package-lock.json", installed(listed))
    write(repo / "app" / "node_modules" / "z" / "package.json", '{"version": "1.0.0"}')
    write(head / "app" / "package-lock.json", lock({**listed, "node_modules/foo": {**FOO, "version": "2.0.0"}}))
    root, own = publish(tree, NODE, app)
    assert root.path and own.path is None and "app/node_modules/foo" in own.reason
    assert not os.path.exists(os.path.join(os.path.dirname(root.path), "app", "node_modules", "z"))
    snapshot._empty(slot.path)
    [own] = publish(tree, app)  # without the root's nothing stands in for it
    assert own.path and own.missing == ("app/node_modules/foo",)
    snapshot._empty(slot.path)
    write(head / "node_modules" / "foo" / "index.js", "tracked")  # the head has one of its own
    [own] = publish(tree, app)
    assert own.path is None and "would get node_modules/foo in its place" in own.reason


@pytest.mark.parametrize("app_first", [True, False])
def test_a_directory_that_isnt_given_stands_in_for_nothing(tree, app_first):
    """antigravity-1 on PR #497: whatever the order the directories are listed in."""
    repo, head, _ = tree
    app = {"dir": "app/node_modules", "lockfile": "app/package-lock.json"}
    write(repo / "app" / "node_modules" / ".package-lock.json", installed({"node_modules/z": FOO}))
    write(repo / "app" / "node_modules" / "z" / "package.json", '{"version": "1.0.0"}')
    write(head / "app" / "package-lock.json", lock({"node_modules/z": FOO, "node_modules/foo": {**FOO, "version": "2.0.0"}}))
    write(repo / "node_modules" / "foo" / "package.json", '{"version": "0.9.0"}')  # not what npm's record says
    given = {d.dir: d for d in publish(tree, *([app, NODE] if app_first else [NODE, app]))}
    assert given["node_modules"].path is None and "isn't what is installed" in given["node_modules"].reason
    assert given["app/node_modules"].path and given["app/node_modules"].missing == ("app/node_modules/foo",)


@pytest.mark.parametrize("root_first", [True, False])
def test_one_lockfiles_directories_are_judged_apart(tree, root_first):
    repo, head, _ = tree
    nested = {"dir": "packages/a/node_modules", "lockfile": "package-lock.json"}
    have = {**LOCK, "packages/a/node_modules/w": FOO, "packages/a/node_modules/x": FOO}
    write(repo / "node_modules" / ".package-lock.json", installed(have))
    for name in "wx":
        write(repo / "packages" / "a" / "node_modules" / name / "package.json", '{"version": "1.0.0"}')
    write(head / "package-lock.json", lock({**have, "packages/a/node_modules/x/node_modules/w": {**FOO, "version": "2.0.0"}}))
    given = {d.dir: d for d in publish(tree, *([NODE, nested] if root_first else [nested, NODE]))}
    assert given["packages/a/node_modules"].path is None and given["node_modules"].path


def test_a_directory_isnt_refused_for_a_package_only_another_one_would_load(tree):
    """codex-5 on PR #497: bar, in packages/a's own, is all that would load packages/node_modules' foo."""
    repo, head, _ = tree
    nested = {"dir": "packages/a/node_modules", "lockfile": "package-lock.json"}
    third = {"dir": "packages/node_modules", "lockfile": "packages/package-lock.json"}
    have = {**{k: v for k, v in LOCK.items() if k != "node_modules/foo"}, "packages/a/node_modules/bar": FOO}
    shutil.rmtree(repo / "node_modules" / "foo")
    (repo / "node_modules" / ".bin" / "foo").unlink()
    write(repo / "node_modules" / ".package-lock.json", installed(have))
    write(repo / "packages" / "a" / "node_modules" / "bar" / "package.json", '{"version": "1.0.0"}')
    write(head / "package-lock.json", lock({**have, "packages/a/node_modules/bar/node_modules/foo": {**FOO, "version": "2.0.0"}}))
    write(repo / "packages" / "node_modules" / ".package-lock.json", installed({"node_modules/foo": FOO}))
    write(repo / "packages" / "node_modules" / "foo" / "package.json", '{"version": "1.0.0"}')
    write(head / "packages" / "package-lock.json", lock({"node_modules/foo": FOO}))
    for order in ([NODE, nested, third], [third, nested, NODE], [nested, NODE, third]):
        snapshot._empty(tree[2].path)
        given = {d.dir: d for d in publish(tree, *order)}
        assert given["node_modules"].path and given["packages/node_modules"].path
        assert "packages/node_modules/foo in its place" in given["packages/a/node_modules"].reason


@pytest.mark.parametrize("key", ["node_modules/../../canary", "node_modules//canary", "/node_modules/canary",
                                 "x/../../node_modules/canary", "node_modules/./canary", "node_modules", "x/node_modules"])
def test_a_lockfile_path_that_leads_elsewhere_is_never_looked_up(tree, monkeypatch, key):
    """codex-4 on PR #497: the head's lockfile is the change's own, so nobody reviewed it yet."""
    write(tree[1] / "package-lock.json", lock({**LOCK, key: {"version": "1.0.0"}}))
    monkeypatch.setattr(deps, "_there", lambda *a: pytest.fail("looked up"))
    [d] = publish(tree)
    assert d.path is None and "0 packages differ and 1 are missing" in d.reason


def test_nothing_is_looked_up_through_a_link_out_of_the_head(tree, env):
    outside = env["tmp"] / "outside"
    write(outside / "node_modules" / "z" / "package.json", "{}")
    (tree[1] / "out").symlink_to(outside)
    assert not deps._there(str(tree[1]), "out/node_modules/z") and not deps._there(str(tree[1]), "../outside")
    assert deps._there(str(tree[1]), "packages/a/index.js") and deps._there(str(tree[1]), "out")
    write(tree[1] / "package-lock.json", lock({**LOCK, "out/b/node_modules/z": {"version": "1.0.0"}}))
    assert publish(tree)[0].missing == ("out/b/node_modules/z",)  # nothing known to stand in for it


def test_a_missing_packages_own_dependencies_are_nobodys(tree):
    z = {"version": "1.0.0", "integrity": "sha512-z"}
    write(tree[1] / "package-lock.json", lock({**LOCK, "node_modules/z": z,
                                               "node_modules/z/node_modules/foo": {**FOO, "version": "2.0.0"}}))
    [d] = publish(tree)
    assert d.path and d.missing == ("node_modules/z", "node_modules/z/node_modules/foo")


def test_the_prompt_names_what_isnt_installed(tree):
    d = deps.Deps(dir="node_modules", lockfile="package-lock.json", path="/slot/d/node_modules", checked="npm",
                  missing=("node_modules/z", "node_modules/@s/y"))
    worker = SimpleNamespace(installed_deps=lambda snap: [d])
    for brief in (False, True):
        text = " ".join(Worker.commands_deps(worker, None, brief).split())
        assert "2 of the packages it lists are NOT installed (node_modules/z, node_modules/@s/y): code that imports" in text
    d.missing = ()
    assert "NOT installed" not in Worker.commands_deps(worker, None)


@pytest.mark.parametrize("change", [
    lambda nm: shutil.rmtree(nm / "foo"),  # listed, but not there
    lambda nm: write(nm / "extra" / "package.json", "{}"),  # there, but not listed
    lambda nm: write(nm / "foo" / "node_modules" / "@n" / "b" / "package.json", "{}"),  # nested
    lambda nm: write(nm / "foo" / "package.json", '{"version": "0.9.0"}'),
    lambda nm: (nm / "@x" / "y" / "package.json").unlink(),
    lambda nm: (nm / "@o" / "a").unlink(),  # a workspace package's link, listed but not there
    lambda nm: ((nm / "@o" / "a").unlink(), (nm / "@o" / "a").symlink_to("../foo")),  # to something else
    lambda nm: (nm / "b").symlink_to("../packages/a"),  # not listed
    lambda nm: ((nm / "foo" / "node_modules").mkdir(), (nm / "foo" / "node_modules" / "b").symlink_to("../../@x/y")),
])
def test_an_npm_record_that_isnt_what_is_installed_is_refused(tree, change):
    # An interrupted install leaves the earlier record (codex-3 on PR #456).
    write(tree[0] / "node_modules" / "foo" / "test" / "node_modules" / "fixture" / "x")  # a package's own files
    assert publish(tree)[0].path
    snapshot._empty(tree[2].path)
    change(tree[0] / "node_modules")
    [d] = publish(tree)
    assert d.path is None and "npm's install record isn't what is installed: 1 packages" in d.reason
    assert os.listdir(tree[2].path) == []


def test_without_a_usable_record_npms_directory_is_not_given(tree):
    record = tree[0] / "node_modules" / ".package-lock.json"
    record.write_text("{")
    assert "npm's install record has no list of packages" in publish(tree)[0].reason
    record.unlink()
    assert publish(tree)[0].reason == "npm's install record isn't there"
    install_ = lock(LOCK)
    record.write_bytes(install_)
    (tree[1] / "package-lock.json").unlink()
    assert publish(tree)[0].reason == "the head's package-lock.json isn't there"


def test_another_lockfile_must_be_the_heads_and_the_install_is_called_unchecked(tree):
    repo, head, _ = tree
    yarn = {**NODE, "lockfile": "yarn.lock"}
    write(repo / "yarn.lock", "a\n")
    write(head / "yarn.lock", "b\n")
    assert publish(tree, yarn)[0].reason == "the checkout's yarn.lock isn't the head's"
    write(repo / "yarn.lock", "b\n")
    [d] = publish(tree, yarn)
    assert d.path and not d.checked


def test_a_directory_that_cant_be_shown_doesnt_keep_the_others_out(tree, env):
    repo, head, _ = tree
    write(repo / "yarn.lock", "b\n")
    write(head / "yarn.lock", "b\n")
    (repo / "linked").symlink_to(env["tmp"])
    write(repo / "tracked" / "x")
    write(head / "tracked" / "x")
    write(repo / "new" / "node_modules" / "x")
    write(repo / "creds" / "sub" / "x")
    write(repo / ".claude" / "node_modules" / "x")
    want = [{"dir": d, "lockfile": "yarn.lock"} for d in ("none", "linked", "tracked", "new/node_modules", "creds",
                                                             ".claude/node_modules")]
    got = publish(tree, *want, NODE, masked=[str(repo / "creds" / "sub")])
    assert [d.reason for d in got] == ["the checkout has no such directory", "it is behind a symlink",
                                       "the head has files of its own there", "the head has no directory for it",
                                       "it is in, or holds, a path commands can't read",
                                       "its name is one of those agent-bus never shows (credentials or tool "
                                       "configuration)", ""]
    assert os.listdir(f"{tree[2].path}/d") == ["node_modules"]


def test_the_config_sets_the_caps(env, tree):
    """#478: an ordinary npm install could be just over a cap nothing could raise."""
    conf = cfg.Config.load()
    assert (conf.max_review_deps_files, conf.max_review_deps_bytes) == (deps.MAX_ENTRIES, deps.MAX_BYTES) == (
        200_000, 1 << 30)
    repo, head, slot = tree
    (over,) = deps.publish(slot, stage(), str(repo), str(head), [NODE], [], max_entries=3)
    assert "cap of 3 files" in over.reason and "raise max_review_deps_files" in over.reason
    (over,) = deps.publish(slot, stage(), str(repo), str(head), [NODE], [], max_bytes=1)
    assert "cap of 0 MiB" in over.reason and "raise max_review_deps_bytes" in over.reason
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    for key in ("max_review_deps_files", "max_review_deps_bytes"):
        for bad in (0, -1, True, "9", 1.5):
            path.write_text(json.dumps({**json.loads(path.read_text()), key: bad}))
            with pytest.raises(ValueError, match=f"{key} must be a whole number"):
                cfg.Config.load()
        path.write_text(json.dumps({**json.loads(path.read_text()), key: 7}))
        assert getattr(cfg.Config.load(), key) == 7


def test_the_caps_and_a_change_during_the_copy(tree, monkeypatch):
    repo, head, _ = tree
    write(repo / "yarn.lock", "b\n")
    write(head / "yarn.lock", "b\n")
    write(repo / "big" / "x", "x" * 5000)
    monkeypatch.setattr(deps, "MAX_BYTES", 4000)
    big, node = publish(tree, {"dir": "big", "lockfile": "yarn.lock"}, NODE)
    assert "over agent-bus's cap" in big.reason and node.path  # the big one's bytes don't count against it
    snapshot._empty(tree[2].path)
    monkeypatch.setattr(deps, "MAX_ENTRIES", 3)
    assert "cap of 3 files" in publish(tree)[0].reason
    monkeypatch.setattr(deps, "MAX_ENTRIES", 100)
    orig = deps._Copy.tree

    def reinstalled(self, d):
        out = orig(self, d)
        write(repo / "node_modules" / ".package-lock.json", installed({**LOCK, "node_modules/foo": {**FOO, "x": 1}}))
        return out
    monkeypatch.setattr(deps._Copy, "tree", reinstalled)
    assert publish(tree)[0].reason == deps.CHANGED and os.listdir(tree[2].path) == []


def test_no_directory_swapped_for_a_link_meanwhile_is_followed(tree, env, monkeypatch):
    # codex-1 on PR #456: checked as a directory, and a link by the time it is read.
    outside = write(env["tmp"] / "outside" / "s.txt", "s3cret").parent
    foo, orig = tree[0] / "node_modules" / "foo", deps._open

    def swap(top, rel, flags):
        if rel == "node_modules/foo" and not foo.is_symlink():
            shutil.rmtree(foo)
            foo.symlink_to(outside)
        return orig(top, rel, flags)
    monkeypatch.setattr(deps, "_open", swap)
    [d] = publish(tree)
    assert d.path is None and "could not be copied" in d.reason and os.listdir(tree[2].path) == []


@pytest.mark.parametrize("change", [
    lambda nm: write(nm / "foo" / "new.js"),
    lambda nm: (nm / "foo" / "index.js").unlink(),
    lambda nm: shutil.rmtree(nm / "@x"),
])
def test_a_tree_that_changed_after_it_was_read_isnt_given(tree, monkeypatch, change):
    orig = deps._Copy.tree

    def then(self, d):
        out = orig(self, d)
        change(tree[0] / "node_modules")
        return out
    monkeypatch.setattr(deps._Copy, "tree", then)
    assert publish(tree)[0].reason == deps.CHANGED


@pytest.mark.parametrize("kernel", [True, False])
def test_a_file_that_grows_as_it_is_read_stays_within_what_was_counted(tree, monkeypatch, kernel):
    if not kernel:
        monkeypatch.delattr(os, "copy_file_range", raising=False)
    orig, sizes = deps._bytes, []

    def grow(src, dst, size):
        with open(tree[0] / "node_modules" / "foo" / "index.js", "a") as f:
            f.write("x" * 5000)
        orig(src, dst, size)
        dst.flush()
        sizes.append((size, os.fstat(dst.fileno()).st_size))
    monkeypatch.setattr(deps, "_bytes", grow)
    assert publish(tree)[0].reason == deps.CHANGED
    assert all(want == got for want, got in sizes)


def test_a_failed_publication_leaves_nothing_in_the_slot(tree, monkeypatch):
    # codex-2 on PR #456: the slot is what the commands are granted.
    def fail(*a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(deps._Copy, "link", fail)
    with pytest.raises(OSError):
        publish(tree)
    assert os.listdir(tree[2].path) == [] and not stage().exists()


def test_a_state_directory_on_another_mount_still_publishes_whole(tree, monkeypatch):
    orig = os.rename

    def rename(a, b, **kw):
        if str(a) == str(stage()):
            raise OSError(18, "Invalid cross-device link")
        return orig(a, b, **kw)
    monkeypatch.setattr(os, "rename", rename)
    [d] = publish(tree)
    assert os.listdir(tree[2].path) == ["d"] and os.path.exists(f"{d.path}/foo/index.js")


def test_links_that_fail_halfway_are_taken_back(tree, env, monkeypatch):
    given = publish(tree)
    orig, n = os.symlink, []

    def symlink(a, b, **kw):
        n.append(b)
        if len(n) == 3:
            raise OSError(28, "No space left on device")
        return orig(a, b, **kw)
    monkeypatch.setattr(os, "symlink", symlink)
    with pytest.raises(OSError):
        copy_of(tree, env, given)
    assert not (env["tmp"] / "copy" / "node_modules").exists() and (env["tmp"] / "copy" / "packages").is_dir()


def test_bytes_are_copied_where_the_kernel_cant(tree, monkeypatch):
    def refuse(*a):
        raise OSError(18, "Invalid cross-device link")
    monkeypatch.setattr(os, "copy_file_range", refuse, raising=False)
    [d] = publish(tree)
    assert open(f"{d.path}/foo/index.js").read() == "module.exports = 'installed'\n"


# ---------------------------------------------------------------- a review


def checkout(repo):
    """The installed tree in a repo that git_repo made: its lockfile and workspace are committed."""
    write(repo / "package-lock.json", lock(LOCK))
    write(repo / "packages" / "a" / "index.js", "head\n")
    write(repo / ".gitignore", "node_modules/\n")
    genv = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
    for a in (["add", "."], ["commit", "-qm", "lock"]):
        subprocess.run(["git", *a], cwd=repo, check=True, env=genv, capture_output=True)
    install(repo)


@pytest.fixture
def turns(monkeypatch):
    """What each command turn's node_modules held while its CLI ran."""
    seen = []
    orig = Worker.isolation_gate

    def gate(self, ad, commands, cwd):
        if commands is True:
            f = os.path.join(cwd, "node_modules", "foo", "index.js")
            seen.append(os.path.exists(f) and os.path.realpath(f))
        return orig(self, ad, commands, cwd)
    monkeypatch.setattr(Worker, "isolation_gate", gate)
    return seen


def test_a_command_turn_reads_them_and_is_told_so_again_when_resumed(env, no_spawn, monkeypatch, turns):
    opt_in(env, review_deps=[NODE])
    bus, repo = env["bus"], env["repo"]
    _, commit = git_repo(repo)
    checkout(repo)
    base, h1 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                              text=True).stdout.strip(), commit("one\n")
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, h1)["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    first = calls(env)[-1]
    slot = turns[0].split("/d/node_modules/")[0]
    assert slot in snapshot.slot_paths() and os.listdir(slot) == []  # emptied when the job ended
    line = prompts.DEPS_CHECKED.format(dir="node_modules", path=f"{slot}/d/node_modules", lockfile="package-lock.json",
                                       left_out=prompts.DEPS_WORKSPACE.format(n=1))
    assert prompts.COMMANDS_DEPS + line in first["prompt"]
    # Nothing of the sandbox is wider: the slot is the one directory not masked, and isn't writable.
    fs = filesystem(flag_values(first["argv"], "-c"))
    assert slot not in fs and [k for k, v in fs.items() if v != "none"] == [":root", first["cwd"]]
    # The next head's lockfile isn't what is installed: the resumed pass is told, and still runs commands.
    write(repo / "package-lock.json", lock({**LOCK, "node_modules/foo": {**FOO, "version": "2.0.0"}}))
    h2 = commit("two\n")
    Service(bus, HUMAN).request_review("codex", str(repo), base, h2, prev_head_commit_id=h1)
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    second = calls(env)[-1]
    assert "resume" in second["argv"] and turns[1] is False and second["cwd_writable"]
    assert prompts.COMMANDS_DEPS_NONE + "\n  - node_modules: not there, because what is installed isn't what the " \
        "head's package-lock.json says" in second["prompt"]
    assert [e["text"].split(",")[0] for e in bus.events(tid, kind="review_deps")][0].startswith("node_modules: ")


def test_an_antigravity_turn_may_read_their_copy(env, no_spawn, monkeypatch, turns):
    opt_in(env, review_deps=[NODE])
    offline(env)
    monkeypatch.setattr(peers.AntigravityAdapter, "commands_unavailable", lambda self: None)
    monkeypatch.setattr(deps, "_installed", lambda *a: ("pnpm", b"", ()))
    monkeypatch.setattr(deps, "_read", lambda *a: b"")
    install(env["repo"])
    _, by = run_agy(env, monkeypatch)
    copied = turns[0].removesuffix("/foo/index.js")
    assert copied.endswith("/d/node_modules") and f"node_modules, at {copied}:" in by["antigravity"]["prompt"]
    argv = by["antigravity"]["argv"]
    assert f"read_file({copied})" in json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"]


def test_without_a_free_slot_the_turn_runs_its_commands_without_them(env, no_spawn, monkeypatch, turns):
    opt_in(env, review_deps=[NODE])
    monkeypatch.setattr(snapshot, "READ_SLOTS", 0)
    _, by = run_review(env, monkeypatch, reviewers=("codex",))
    assert by["codex"]["cwd_writable"] and turns == [False]
    assert "node_modules: not there, because none of the 0 read slots is free" in by["codex"]["prompt"]


def test_a_turn_whose_links_failed_is_told_and_keeps_its_commands(env, no_spawn, monkeypatch, turns):
    opt_in(env, review_deps=[NODE])

    def fail(*a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(deps, "link_into", fail)
    _, by = run_review(env, monkeypatch, reviewers=("codex",))
    assert by["codex"]["cwd_writable"]
    assert by["codex"]["prompt"].endswith(prompts.DEPS_NOT_LINKED.format(why="No space left on device"))


def test_a_repo_that_names_none_is_told_nothing(env, no_spawn, monkeypatch, turns):
    opt_in(env)
    _, by = run_review(env, monkeypatch)
    assert not any("Dependencies" in c["prompt"] for c in by.values())


def test_a_read_only_reviewer_isnt_told_of_them(env, no_spawn, monkeypatch, turns):
    opt_in(env, review_deps=[NODE])
    _, by = run_review(env, monkeypatch)
    assert "Dependencies" in by["codex"]["prompt"] and "Dependencies" not in by["claude"]["prompt"]


def test_a_reviews_copy_is_held_to_the_configs_caps(env, no_spawn, monkeypatch):
    seen = []
    orig = deps.publish

    def publish(*a, **k):
        seen.append(orig(*a, **k))
        return seen[-1]
    monkeypatch.setattr(deps, "publish", publish)
    bus, repo = env["bus"], env["repo"]
    _, commit = git_repo(repo)
    checkout(repo)
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    opt_in(env, review_deps=[NODE])
    path = env["tmp"] / "config" / "agent-bus" / "config.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "max_review_deps_files": 3}))
    tid = Service(bus, HUMAN).request_review("codex", str(repo), base, commit("one\n"))["thread"]["id"]
    Worker(bus, bus.jobs(tid)[-1]["id"]).run()
    ((d,),) = seen
    assert d.path is None and "cap of 3 files" in d.reason


def test_the_prompts_keep_the_rule_against_running_the_suite():
    assert "no reason to run the test suite" in flat(prompts.COMMANDS_DEPS)
    assert "never the suite" in flat(prompts.COMMANDS_DEPS_BRIEF)


@live
def test_live_the_broker_shows_them_read_only(tree, env):
    [d] = publish(tree)
    copy = snapshot.work_root() / "t-x" / "c"
    copy.parent.mkdir(parents=True)
    snapshot.copy_writable(tree[1], copy)
    copy = os.path.realpath(copy)
    deps.link_into(copy, [d])
    spec = broker.load_spec({broker.SPEC_ENV: broker.write_spec(copy, "j", time.time() + 60, read_dirs=[tree[2].path]),
                             "AGENT_BUS_PEER": "j", broker.WORK_ENV: broker.work_top()})
    out = broker.run(spec, "cat node_modules/foo/index.js node_modules/@o/a/index.js; echo x > node_modules/foo/new; "
                           "chmod u+w node_modules/foo; mkdir node_modules/.cache && echo cached").output
    assert "'installed'" in out and "\nhead\n" in out and "cached" in out
    assert out.count("Read-only file system") == 2 and not os.path.exists(f"{d.path}/foo/new")
