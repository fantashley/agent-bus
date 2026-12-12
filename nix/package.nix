{ lib, python3Packages, git, jujutsu, ps, openssh, withJujutsu ? true }:

python3Packages.buildPythonApplication {
  pname = "agent-bus";
  version = "0.5.0"; # x-release-please-version
  pyproject = true;
  # Only what the build and its tests read, so a README, docs or CI edit leaves the out path
  # (and a review's head build) as it was. No bytecode a local test run left behind.
  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.intersection
      (lib.fileset.unions [ ../src ../tests ../skills ../nix ../pyproject.toml ../flake.nix ../flake.lock ../LICENSE ])
      (lib.fileset.fileFilter (file: !file.hasExt "pyc") ../.);
  };

  build-system = [ python3Packages.setuptools ];
  dependencies = [ python3Packages.mcp ];

  # Reviews diff pinned commits with the repo's own tool: jj in a jj repo (when
  # jj is installed), git otherwise. git is always on the wrapped PATH; jj only
  # when withJujutsu (plain-git users can build without it).
  makeWrapperArgs = [ "--suffix" "PATH" ":" (lib.makeBinPath ([ git ] ++ lib.optional withJujutsu jujutsu)) ];

  # The PATH the caller gave, before the wrapper's own additions: the MCP restart shim starts
  # each later build's server with it, so that build's wrapper adds its own (#139).
  postFixup = ''
    sed -i '1a export AGENT_BUS_CALLER_PATH="$PATH"' $out/bin/agent-bus
    grep -q AGENT_BUS_CALLER_PATH $out/bin/agent-bus
  '';

  # The agent-bus skill (the how-to agents read), installed with the build it describes so
  # the Home Manager module can ship it to each client (see nix/plugins.nix).
  postInstall = ''
    mkdir -p $out/share/agent-bus
    cp -r skills $out/share/agent-bus/skills
  '';

  # PyYAML: the skill tests parse SKILL.md's frontmatter as real YAML (#161); not a runtime dependency.
  # ps: without /proc (macOS) procinfo reads process parents and start times from ps, and a
  # Nix build's PATH has no /bin, so the session-reattach and mail-notice tests need one.
  # pytest-xdist: its setup hook runs the suite on one worker per build core
  # (--numprocesses=$NIX_BUILD_CORES; dontUsePytestXdist turns that off). The suite is mostly
  # waiting on subprocesses and timeouts, so ~30 s instead of ~5 min serially, which every
  # review's head build waits for.
  # openssh: one test asks `ssh -G` what it makes of the argv a remote turn's pipe is opened
  # with (#18); it never connects anywhere.
  nativeCheckInputs = [ python3Packages.pytestCheckHook python3Packages.pytest-xdist python3Packages.pyyaml git ps openssh ]
    ++ lib.optional withJujutsu jujutsu;
  # The review tests make throwaway git (and jj) repos, which want a user and a writable home.
  preCheck = ''
    export HOME=$(mktemp -d)
    export JJ_USER=test JJ_EMAIL=test@example.com
    export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.com
    export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.com
  '';

  meta = {
    description = "Local message bus that lets Claude Code, Codex, Antigravity and Copilot CLI talk to each other over MCP";
    mainProgram = "agent-bus";
    license = lib.licenses.mit;
    platforms = lib.platforms.unix;
  };
}
