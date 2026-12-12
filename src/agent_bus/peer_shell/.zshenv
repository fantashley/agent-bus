# agent-bus: the startup file of a Codex reviewer's commands, as BASH_ENV (bash -c) and in ZDOTDIR
# (zsh).  sh -c reads neither (the prompt says so for NO_PROXY).
# (#356) With network on, Codex sets NO_PROXY empty in the commands' environment, so a test's
# request to its own server on 127.0.0.1 goes through codex's proxy, which fails the whole
# command.  Loopback names only: the commands' loopback is their own network namespace's.
export NO_PROXY=localhost,127.0.0.1,::1 no_proxy=localhost,127.0.0.1,::1
# (#374) The commands' temporary directory, inside their copy: /tmp isn't writable for them.  Set
# here, in the confined shell, from a name of agent-bus's own, never as TMPDIR in Codex's own
# environment policy: Codex's sandbox launcher keeps its mount registry under the TMPDIR it is
# given, and that must stay out of the commands' reach.  Once, for the command's first shell: a
# shell it starts inherits these, or keeps a TMPDIR the command gave it.
if [ -n "${AGENT_BUS_TMPDIR-}" ]; then
  [ -d "$AGENT_BUS_TMPDIR" ] || mkdir -m 700 "$AGENT_BUS_TMPDIR" 2>/dev/null
  export TMPDIR="$AGENT_BUS_TMPDIR" TMP="$AGENT_BUS_TMPDIR" TEMP="$AGENT_BUS_TMPDIR"
  [ -z "${ZSH_VERSION-}" ] || TMPPREFIX="$TMPDIR/zsh"
  unset AGENT_BUS_TMPDIR
fi
