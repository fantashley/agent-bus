# agent-bus (#17 stage 2): the startup file of a writable Codex turn's commands, as BASH_ENV
# (bash -c) and in ZDOTDIR (zsh), whatever the turn's network.  It caps the size of every file a
# command (and anything it starts) writes at 10 MiB, agent-bus's per-file commit cap, soft and hard
# limit both, which an unprivileged process can't raise again; a shell that can't set it runs
# nothing.  zsh counts 512-byte blocks, bash 1024-byte ones.  And NO_PROXY as for a reviewer's
# commands (peer_shell/.zshenv): loopback names only.
if [ -n "${ZSH_VERSION-}" ]; then ulimit -f 20480 || exit 97; else ulimit -f 10240 || exit 97; fi
export NO_PROXY=localhost,127.0.0.1,::1 no_proxy=localhost,127.0.0.1,::1
