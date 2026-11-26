import os
import stat

from comun.configuracion import auth_configured, configure_auth, configure_mexc_credentials, load_project_env


def test_env_file_loads_auth_without_printing_or_overriding_environment(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "QUANTLAB_API_USERNAME=local-operator\n"
        "QUANTLAB_API_PASSWORD='a value with spaces # kept'\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("QUANTLAB_API_USERNAME", raising=False)
    monkeypatch.delenv("QUANTLAB_API_PASSWORD", raising=False)

    load_project_env(env_file)

    assert auth_configured()
    assert os.environ["QUANTLAB_API_USERNAME"] == "local-operator"
    assert os.environ["QUANTLAB_API_PASSWORD"] == "a value with spaces # kept"


def test_process_environment_wins_over_env_file(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "QUANTLAB_API_USERNAME=file-user\nQUANTLAB_API_PASSWORD=file-password\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("QUANTLAB_API_USERNAME", "exported-user")
    monkeypatch.setenv("QUANTLAB_API_PASSWORD", "exported-password")

    load_project_env(env_file)

    assert os.environ["QUANTLAB_API_USERNAME"] == "exported-user"
    assert os.environ["QUANTLAB_API_PASSWORD"] == "exported-password"


def test_auth_wizard_writes_private_file_and_preserves_other_settings(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("QUANTLAB_HISTORICAL_BACKFILL_ENABLED=false\n", encoding="utf-8")
    monkeypatch.setattr("builtins.input", lambda _prompt: "fixture-operator")
    prompts = iter(("fixture password with enough length", "fixture password with enough length"))
    monkeypatch.setattr("getpass.getpass", lambda _prompt: next(prompts))

    configure_auth(env_file)

    contents = env_file.read_text(encoding="utf-8")
    assert "QUANTLAB_HISTORICAL_BACKFILL_ENABLED=false" in contents
    assert "QUANTLAB_API_USERNAME=fixture-operator" in contents
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


def test_mexc_wizard_writes_private_file_and_preserves_other_settings(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("QUANTLAB_HISTORICAL_BACKFILL_ENABLED=false\n", encoding="utf-8")
    prompts = iter(("fixture-access", "fixture-secret"))
    monkeypatch.setattr("getpass.getpass", lambda _prompt: next(prompts))

    configure_mexc_credentials(env_file)

    contents = env_file.read_text(encoding="utf-8")
    assert "QUANTLAB_HISTORICAL_BACKFILL_ENABLED=false" in contents
    assert "MEXC_ACCESS_KEY=fixture-access" in contents
    assert "MEXC_SECRET_KEY=fixture-secret" in contents
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
