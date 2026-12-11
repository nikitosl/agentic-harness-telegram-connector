from pathlib import Path

from agentic_harness_telegram_connector.config import Config


def make_env(**overrides):
    env = {
        "TELEGRAM_BOT_TOKEN": "token",
        "TELEGRAM_CHAT_ID": "-100123",
        "TELEGRAM_ALLOWED_USER_IDS": "11, 22",
        "AGENT_SERVER_URL": "http://localhost:18000",
    }
    env.update(overrides)
    return env


def test_from_env_parses_ids_and_defaults(tmp_path):
    key_file = tmp_path / "api-key.txt"
    key_file.write_text("secret\n")

    cfg = Config.from_env(make_env(OH_SESSION_API_KEY_PATH=str(key_file)))

    assert cfg.chat_id == -100123
    assert cfg.allowed_user_ids == {11, 22}
    assert cfg.agent_server_url == "http://localhost:18000"
    assert cfg.session_api_key == "secret"
    assert cfg.default_workdir == str(Path.home())
    assert cfg.poll_interval == 3.0
    assert cfg.chrome_path == "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    assert cfg.whisper_url == "http://127.0.0.1:8178/v1"


def test_allows_only_configured_chat_and_users(tmp_path):
    key_file = tmp_path / "api-key.txt"
    key_file.write_text("secret")
    cfg = Config.from_env(make_env(OH_SESSION_API_KEY_PATH=str(key_file)))

    assert cfg.allows(-100123, 11)
    assert not cfg.allows(-100123, 33)
    assert not cfg.allows(-100999, 11)
    assert not cfg.allows(-100123, None)
