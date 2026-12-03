"""Reading a recorded fake codex argv."""


def resumed(argv: list[str]) -> bool:
    """Whether a codex argv resumes a session: `exec -C <dir> resume --json ...` (#17)."""
    return argv[:2] == ["exec", "-C"] and argv[3:5] == ["resume", "--json"]
