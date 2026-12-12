# agent-bus (#356): the startup file of a Codex reviewer's commands with network on, as BASH_ENV
# (bash -c) and in ZDOTDIR (zsh).  sh -c reads neither (the prompt says so).  Codex sets NO_PROXY empty in the commands' environment, so a
# test's request to its own server on 127.0.0.1 goes through codex's proxy, which fails the whole
# command.  Loopback names only: the commands' loopback is their own network namespace's.
export NO_PROXY=localhost,127.0.0.1,::1 no_proxy=localhost,127.0.0.1,::1
