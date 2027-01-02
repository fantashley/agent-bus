"""Small papercuts left in #488 and from the reviews of #490 and #493."""

from agent_bus import broker, cli, deps, doctor, prompts


def test_the_brokered_lines_say_when_a_command_is_stopped():
    text = prompts.BROKER_COMMANDS.format(how="x", limit=120)
    assert f"stopped after {broker.DEFAULT_TIMEOUT_S} seconds" in text and '"timeout_s" (at most 120)' in text


def test_an_empty_profile_without_live_is_refused(env, capsys):
    assert cli.main(["doctor", "--profile", ""]) == 2 and "goes with --live" in capsys.readouterr().err


def test_a_path_that_isnt_plain_isnt_looked_up(tmp_path, monkeypatch):
    monkeypatch.setattr(deps.os.path, "realpath", lambda *a, **k: 1 / 0)
    assert not deps._there(str(tmp_path), "../outside")
