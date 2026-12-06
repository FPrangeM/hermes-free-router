from pathlib import Path

from click.testing import CliRunner

from hermes_router.cli import main


def test_cli_init_models_classify_and_status(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / ".local/share"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-cli-test")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-cli-test")

    runner = CliRunner()

    res_init = runner.invoke(main, ["init"])
    assert res_init.exit_code == 0
    assert (tmp_path / ".config/hermes-router/config.yaml").is_file()

    res_models = runner.invoke(main, ["models"])
    assert res_models.exit_code == 0
    assert "openrouter" in res_models.output

    res_cls = runner.invoke(main, ["classify", "Depurar traceback de deadlock em Python", "--tools"])
    assert res_cls.exit_code == 0
    assert "complex" in res_cls.output.lower()

    res_status = runner.invoke(main, ["status"])
    assert res_status.exit_code == 0
    assert "$0.00" in res_status.output
