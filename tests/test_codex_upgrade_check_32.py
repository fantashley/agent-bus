"""#32: docs/probes/codex_upgrade_check.py compares the codex source doctor's cloud-config
reasoning rests on between a release and a verified build.  No network here: the tag lookup and
the fetches are stubbed."""
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

from agent_bus import doctor

PROBES = Path(__file__).resolve().parents[1] / "docs" / "probes"
pytestmark = pytest.mark.skipif(not PROBES.is_dir(), reason="docs/probes isn't in this source tree")
OLD, NEW = "a" * 40, "b" * 40


@pytest.fixture
def check():
    spec = importlib.util.spec_from_file_location("codex_upgrade_check", PROBES / "codex_upgrade_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_runs_with_a_plain_interpreter():
    out = subprocess.run([sys.executable, "-I", "-S", str(PROBES / "codex_upgrade_check.py"), "--help"],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert "--version" in out.stdout and "--against" in out.stdout
    assert "python3 docs/probes/codex_upgrade_check.py" in (PROBES / "README.md").read_text()


def test_every_source_file_doctor_cites_is_compared():
    """The reasoning's own citations stay in the list the script fetches."""
    text = Path(doctor.__file__).read_text()
    cited = set(re.findall(r"\b((?:cloud-config|login|protocol|exec|config|core)/src/[\w/]+\.rs)\b", text))
    listed = {p for entry, _why, _anchors in doctor.CODEX_CLOUD_SOURCES
              for p in ((entry,) if isinstance(entry, str) else entry)}
    assert {"cloud-config/src/chatgpt.rs", "login/src/auth/manager.rs"} <= cited
    assert cited <= listed


def test_every_verified_entry_names_its_commit_and_tag(check):
    for line, source in doctor.CODEX_CLOUD_VERIFIED.items():
        assert check.version_number(line), line
        assert check._ENTRY.fullmatch(source), source


def test_version_numbers(check):
    assert check.version_number("codex-cli 0.177.3") == "0.177.3"
    assert check.version_number("rust-v0.178.0-alpha.3") == "0.178.0-alpha.3"
    assert check.version_number(" 0.175.0\n") == "0.175.0"
    assert check.version_number("unknown") is None
    assert check.version_number("codex-cli 0.177.3; rm -rf /") is None


def test_baseline_is_the_newest_verified_build_or_the_one_named(check):
    verified = {"codex-cli 0.175.0": f"openai/codex@{OLD} (tag rust-v0.175.0)",
                "codex-cli 0.177.0-alpha.1": f"openai/codex@{'c' * 40} (tag rust-v0.177.0-alpha.1)",
                "codex-cli 0.177.0": f"openai/codex@{NEW} (tag rust-v0.177.0)",
                "codex-cli 0.176.0": "read by hand"}
    assert check.baseline(verified) == ("0.177.0", NEW, "rust-v0.177.0")
    assert check.baseline(verified, "codex-cli 0.175.0") == ("0.175.0", OLD, "rust-v0.175.0")
    with pytest.raises(ValueError):
        check.baseline(verified, "0.176.0")  # no commit to compare with
    with pytest.raises(ValueError):
        check.baseline({})


def test_an_annotated_tag_is_taken_at_its_commit(check):
    """#332: the tag object's own id isn't the release commit."""
    out = f"{'1' * 40}\trefs/tags/rust-v0.175.0\n{'2' * 40}\trefs/tags/rust-v0.175.0^{{}}\n"
    assert check.parse_ls_remote(out, "rust-v0.175.0") == "2" * 40
    assert check.parse_ls_remote(f"{'3' * 40}\trefs/tags/rust-v1.0.0\n", "rust-v1.0.0") == "3" * 40
    assert check.parse_ls_remote(out, "rust-v0.175.1") is None


def _tree(files):
    """A tree for ``files`` ({path: text or an exception to raise when fetched})."""
    return {p: (check_blob(t) if isinstance(t, str) else "e" * 40) for p, t in files.items()}


def check_blob(text):
    import hashlib
    data = text.encode()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _get(old, new):
    def get(commit, path, blob):
        got = {OLD: old, NEW: new}[commit][path]
        if isinstance(got, Exception):
            raise got
        return got
    return get


def _compare(check, sources, old, new):
    return check.compare(sources, OLD, _tree(old), NEW, _tree(new), _get(old, new))


SOURCES = (("a.rs", "first", ("fn keep", "fn gone")), ("b.rs", "second", ()))


def test_identical_sources_are_unchanged_without_a_fetch(check):
    files = {"a.rs": "fn keep\nfn gone\n", "b.rs": "x\n"}
    res = check.compare(SOURCES, OLD, _tree(files), NEW, _tree(files), get=None)
    assert [r["state"] for r in res] == ["unchanged", "unchanged"]
    assert check.verdict(res) == check.UNCHANGED


def test_a_change_shows_its_diff_and_the_cited_names_it_dropped(check):
    res = _compare(check, SOURCES, {"a.rs": "fn keep\nfn gone\n", "b.rs": "x\n"},
                   {"a.rs": "fn keep\nfn renamed\n", "b.rs": "x\n"})
    assert res[0]["state"] == "changed" and res[0]["missing"] == ["fn gone"]
    assert "-fn gone" in res[0]["diff"] and "+fn renamed" in res[0]["diff"]
    assert check.verdict(res) == check.CHANGED


def test_a_removed_file_is_a_change(check):
    res = _compare(check, SOURCES, {"a.rs": "fn keep\n", "b.rs": "x\n"}, {"b.rs": "x\n"})
    assert res[0]["state"] == "removed" and check.verdict(res) == check.CHANGED


def test_a_moved_file_is_compared_across_the_move(check):
    """codex-3: an entry keeps a moved file's earlier paths, so the old and new are diffed, with
    the newest verified build or an older one."""
    moved = ((("new/a.rs", "a.rs"), "first", ("fn keep",)), ("b.rs", "second", ()))
    res = _compare(check, moved, {"a.rs": "fn keep\n", "b.rs": "x\n"}, {"new/a.rs": "fn keep\n", "b.rs": "x\n"})
    assert res[0]["path"] == "a.rs -> new/a.rs" and res[0]["state"] == "unchanged"
    res = _compare(check, moved, {"a.rs": "fn keep\n", "b.rs": "x\n"}, {"new/a.rs": "fn keep\n+\n", "b.rs": "x\n"})
    assert res[0]["state"] == "changed" and res[0]["diff"][:2] == ["--- a/codex-rs/a.rs", "+++ b/codex-rs/new/a.rs"]
    res = _compare(check, moved, {"new/a.rs": "fn keep\n", "b.rs": "x\n"}, {"new/a.rs": "fn keep\n", "b.rs": "x\n"})
    assert res[0]["path"] == "new/a.rs" and check.verdict(res) == check.UNCHANGED


def test_other_files_in_watched_directories_count(check):
    """codex-1: a new or changed file next to the listed ones can feed the loader; tests don't count."""
    base = {"a.rs": "fn keep\nfn gone\n", "b.rs": "x\n", "login/src/auth/new_tests.rs": "t\n",
            "cloud-config/src/old.rs": "o\n", "elsewhere/x.rs": "1\n"}
    new = {**base, "login/src/auth/new_tests.rs": "t2\n", "elsewhere/x.rs": "2\n",
           "login/src/auth/source2.rs": "fn s\n", "cloud-config/src/old.rs": "o2\n"}
    res = _compare(check, SOURCES, base, new)
    extra = {r["path"]: r["state"] for r in res[2:]}
    assert extra == {"cloud-config/src/old.rs": "changed", "login/src/auth/source2.rs": "added"}
    assert check.verdict(res) == check.CHANGED


def test_anything_unfetched_means_no_verdict(check):
    """A file missing at the verified commit (a wrong list or pin) or a fetch that failed."""
    res = _compare(check, SOURCES, {"b.rs": "x\n"}, {"a.rs": "y\n", "b.rs": "z\n"})
    assert res[0]["state"] == "unfetched" and check.verdict(res) == check.UNCHECKED
    res = _compare(check, SOURCES, {"a.rs": "y\n", "b.rs": RuntimeError("HTTP 500")}, {"a.rs": "y\n", "b.rs": "x\n"})
    assert res[1] == {**res[1], "state": "unfetched", "error": "HTTP 500"}
    assert check.verdict(res) == check.UNCHECKED


class _Response:
    def __init__(self, body, length):
        self.body, self.headers = body, {"Content-Length": str(length)}

    def read(self, n):
        return self.body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_a_short_or_altered_download_is_never_compared(check, monkeypatch):
    """codex-2: a body shorter than its Content-Length, a read that fails mid-body, or content
    that doesn't hash to the tree's blob id is a fetch failure."""
    import http.client
    monkeypatch.setattr(check.urllib.request, "urlopen", lambda req, timeout: _Response(b"fn ", 10))
    with pytest.raises(RuntimeError, match="incomplete"):
        check.fetch(OLD, "a.rs", check_blob("fn "))

    def broken(req, timeout):
        raise http.client.IncompleteRead(b"fn")
    monkeypatch.setattr(check.urllib.request, "urlopen", broken)
    with pytest.raises(RuntimeError, match="IncompleteRead"):
        check.fetch(OLD, "a.rs", check_blob("fn "))
    monkeypatch.setattr(check.urllib.request, "urlopen", lambda req, timeout: _Response(b"fn x", 4))
    with pytest.raises(RuntimeError, match="blob id"):
        check.fetch(OLD, "a.rs", check_blob("fn y"))
    assert check.fetch(OLD, "a.rs", check_blob("fn x")) == "fn x"


def test_a_truncated_tree_is_refused(check, monkeypatch):
    import json
    body = json.dumps({"truncated": True, "tree": []}).encode()
    monkeypatch.setattr(check.urllib.request, "urlopen", lambda req, timeout: _Response(body, len(body)))
    with pytest.raises(RuntimeError, match="truncated"):
        check.tree(OLD)
    body = json.dumps({"truncated": False, "tree": [
        {"path": "codex-rs/a.rs", "type": "blob", "sha": "1" * 40},
        {"path": "codex-rs/d", "type": "tree", "sha": "2" * 40},
        {"path": "README.md", "type": "blob", "sha": "3" * 40}]}).encode()
    monkeypatch.setattr(check.urllib.request, "urlopen", lambda req, timeout: _Response(body, len(body)))
    assert check.tree(OLD) == {"a.rs": "1" * 40}


def test_the_installed_codex_isnt_probed_when_found_through_the_directory(check, monkeypatch):
    """codex-4: as doctor, a command whose lookup can depend on the directory isn't run (the turn's
    checkout may hold another one)."""
    from agent_bus import config as cfg, peers
    monkeypatch.setattr(cfg.Config, "load", classmethod(lambda cls: (_ for _ in ()).throw(OSError())))
    monkeypatch.setattr(peers, "cli_identity", lambda command, cwd: ("/bin/codex", "id"))
    monkeypatch.setattr(peers, "probe_version", lambda *a: pytest.fail("probed"))
    for path in ("tools:/bin", "/bin::/usr/bin", ""):
        monkeypatch.setenv("PATH", path)
        version, why = check.installed_version()
        assert version is None and "depends on the directory" in why
    monkeypatch.setenv("PATH", "/bin:/usr/bin")
    monkeypatch.setattr(peers, "probe_version", lambda launch, cwd: "codex-cli 0.177.3")
    assert check.installed_version() == ("codex-cli 0.177.3", "/bin/codex")
    monkeypatch.setattr(cfg.Config, "load", classmethod(lambda cls: type("C", (), {"peer_command": lambda s, a: "bin/codex"})()))
    monkeypatch.setattr(peers, "probe_version", lambda *a: pytest.fail("probed"))
    assert check.installed_version()[0] is None


def test_requests_carry_no_credential(check, monkeypatch):
    """codex-6: nothing a redirect could carry elsewhere."""
    seen = []
    monkeypatch.setenv("GH_TOKEN", "ghp_secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setattr(check.urllib.request, "urlopen",
                        lambda req, timeout: seen.append(dict(req.header_items())) or _Response(b"{}", 2))
    with pytest.raises(RuntimeError):
        check.tree(OLD)
    assert seen and all("Authorization" not in h and "ghp_secret" not in str(h) for h in seen)


def _run(check, monkeypatch, capsys, old, new, args, tags=None):
    tags = tags or {"rust-v0.175.0": OLD, "rust-v0.177.3": NEW}
    monkeypatch.setattr(check.doctor, "CODEX_CLOUD_VERIFIED",
                        {"codex-cli 0.175.0": f"openai/codex@{OLD} (tag rust-v0.175.0)"})
    monkeypatch.setattr(check.doctor, "CODEX_CLOUD_SOURCES", SOURCES)

    def resolve(tag):
        if tag not in tags:
            raise RuntimeError(f"no tag {tag}")
        return tags[tag]
    monkeypatch.setattr(check, "resolve_tag", resolve)
    monkeypatch.setattr(check, "tree", lambda commit: _tree({OLD: old, NEW: new}[commit]))
    monkeypatch.setattr(check, "fetch", _get(old, new))
    code = check.main(args)
    return code, capsys.readouterr().out


def test_main_unchanged_prints_the_line_and_the_checks_still_to_run(check, monkeypatch, capsys):
    files = {"a.rs": "fn keep\nfn gone\n", "b.rs": "x\n"}
    code, out = _run(check, monkeypatch, capsys, files, dict(files), ["--version", "codex-cli 0.177.3"])
    assert code == 0 and "Verdict: unchanged." in out
    assert f'"codex-cli 0.177.3": "openai/codex@{NEW} (tag rust-v0.177.3)",' in out
    assert f"compare/{OLD}...{NEW}" in out
    assert "codex_commands_probe.py" in out and "doctor --live --agent codex" in out
    assert "never edits" in out


def test_main_changed_prints_the_diff_with_control_characters_replaced(check, monkeypatch, capsys):
    code, out = _run(check, monkeypatch, capsys, {"a.rs": "fn keep\nfn gone\n", "b.rs": "x\n"},
                     {"a.rs": "fn keep\n\x1b[2Jfn\tnew\n", "b.rs": "x\n"}, ["--version", "0.177.3"])
    assert code == 1 and "Verdict: changed." in out
    assert "no longer has 'fn gone'" in out and "+?[2Jfn\tnew" in out and "\x1b" not in out
    code, out = _run(check, monkeypatch, capsys, {"a.rs": "fn keep\nfn gone\n", "b.rs": "x\n"},
                     {"a.rs": "fn keep\n", "b.rs": "x\n"}, ["--version", "0.177.3", "--stat"])
    assert code == 1 and "changed (+0 -1)" in out and "-fn gone" not in out


def test_main_couldnt_check(check, monkeypatch, capsys):
    files = {"a.rs": "y\n", "b.rs": "x\n"}
    code, out = _run(check, monkeypatch, capsys, files, files, ["--version", "0.999.0"])
    assert code == 2 and "Verdict: couldn't check. no tag rust-v0.999.0" in out
    # The verified tag no longer names the pinned commit.
    code, out = _run(check, monkeypatch, capsys, files, files, ["--version", "0.177.3"],
                     tags={"rust-v0.175.0": "c" * 40, "rust-v0.177.3": NEW})
    assert code == 2 and "no longer points at the verified commit" in out
    code, out = _run(check, monkeypatch, capsys, files, files, ["--version", "nonsense"])
    assert code == 2 and "Not a codex version" in out
    monkeypatch.setattr(check, "installed_version", lambda: (None, "'codex' isn't found"))
    code, out = _run(check, monkeypatch, capsys, files, files, [])
    assert code == 2 and "isn't found; pass --version" in out


def test_an_already_verified_release_still_has_its_pin_checked(check, monkeypatch, capsys):
    """codex-5."""
    files = {"a.rs": "y\n", "b.rs": "x\n"}
    code, out = _run(check, monkeypatch, capsys, files, files, ["--version", "0.175.0"])
    assert code == 0 and "already in doctor.CODEX_CLOUD_VERIFIED" in out
    code, out = _run(check, monkeypatch, capsys, files, files, ["--version", "0.175.0"],
                     tags={"rust-v0.175.0": "c" * 40})
    assert code == 2 and "no longer points at the verified commit" in out
