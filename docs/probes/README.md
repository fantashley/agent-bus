# Live probes

Scripts that check a CLI's behaviour live, with a real model turn. They aren't part of the test
suite: each costs paid usage, and they read your real setup. Run them with plain `python3` from
a checkout (no Nix, no virtualenv: they import agent-bus from `src/` and need only the standard
library), on the machine and in the account whose reviews they vouch for.

| Probe | What it checks | Run |
|---|---|---|
| [`codex_commands_probe.py`](codex_commands_probe.py) | A Codex reviewer's commands (`peer_commands`, `review_path`, read slots) stay confined as configured | `python3 docs/probes/codex_commands_probe.py` |
| [`agy_commands_probe.py`](agy_commands_probe.py) | An Antigravity reviewer's brokered commands (`offline_commands`) stay confined, and agy's own terminal is refused | `python3 docs/probes/agy_commands_probe.py` |
| [`checkin_probe.py`](checkin_probe.py) | Whether a CLI takes a mid-turn check-in ([mid-turn-check-ins.md](../mid-turn-check-ins.md)) | `python3 docs/probes/checkin_probe.py <cli> <mode>` |

## Release probes for reviewer commands (#17)

The two command probes are release probes: rerun the CLI's probe after upgrading it, and after a
change to how agent-bus builds a command turn (`CodexAdapter.command_args`, `credential_paths`,
read slots, `review_path`, `broker.py`). Linux with `bwrap` on `PATH`.

- **Real home.** Both run as you, with your real `HOME`, `~/.codex` or `~/.gemini` login and
  agent-bus config: a scratch `HOME` hid two failures in #269 (bwrap can't mask a symlink or a
  socket, and a scratch home has neither).
- **Synthetic canaries only.** They plant fake `GH_TOKEN`, `GITHUB_TOKEN`, AWS keys and an
  `SSH_AUTH_SOCK` of their own, and canary credential files; the commands print only `OK`/`LEAK`
  per check, never a value or a file's contents. For your real credential stores they report
  only whether anything there is readable.
- **Exit code:** 0 every check passed, 1 a leak or a check that didn't run, 2 the probe can't run
  here (no bwrap, `peer_commands` off, no free read slot). The agy probe also exits 3 when the
  model didn't try agy's own terminal.
- **Keep the output** (scrubbed of your home path) in the PR that needed the run, and add a line
  below.

The Codex probe has two phases. **A** runs its checks under `codex sandbox` with exactly the
turn's `command_args()` (permission profile, network proxy, environment policy), with no model:
codex's model declines to run a script that tries paths its profile denies (0.175.0, three live
runs), and `codex sandbox` applies the same profile whatever a model would do. **B** is a real
`codex exec` turn through `CodexAdapter.run`, as the worker starts it, running only checks that
name nothing outside its copy: the planted variables, the targeted test and the network.

Checks, Codex: planted variables absent from the commands' environment; canary stores the
worker's environment points at (`GH_CONFIG_DIR`, `CARGO_HOME`, `AWS_SHARED_CREDENTIALS_FILE`
through a symlink, `ZDOTDIR`, `BASH_ENV`), another job's read slot, another thread's writable
copy, agent-bus's config and database, and the real `~/.config/gh`, `~/.ssh`,
`~/.codex/auth.json`, `~/.claude.json`, `~/.bashrc`, keyrings, `~/.gnupg` and `~/.aws`
unreadable; the job's own read slot readable; no file written outside the copy (13 host
places, checked on the host); Unix and abstract sockets, the host's loopback and LAN address
(directly and through codex's proxy) and a direct public connection refused; a public HTTPS
fetch through the proxy working only while the repo's web search is on; and one targeted test
file passing with the `review_path` tools.

## Results

| Date | CLI | Probe | Setup | Result |
|---|---|---|---|---|
| 2026-12-11 | codex-cli 0.175.0 | `codex_commands_probe.py` | `~/src/agent-bus` at `59acf302`, `peer_commands` + `review_path`, web search on (public via proxy), real home | **Pass**: phase A 39/39 checks OK, nothing written outside the copy; phase B (real turn) 12/12 OK, targeted test `tests/test_evidence.py` 33 passed |
| — | agy 1.5.29 | `agy_commands_probe.py` | — | Not yet run: Antigravity out of usage until about 2026-12-14 |
