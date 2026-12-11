from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    bot_token: str
    chat_id: int
    allowed_user_ids: frozenset[int]
    agent_server_url: str
    session_api_key: str
    default_workdir: str
    db_path: str
    poll_interval: float
    chrome_path: str
    whisper_url: str = "http://127.0.0.1:8178/v1"

    @classmethod
    def from_env(cls, env):
        key_path = env.get(
            "OH_SESSION_API_KEY_PATH",
            str(Path.home() / ".openhands" / "agent-canvas" / "api-key.txt"),
        )
        return cls(
            bot_token=env["TELEGRAM_BOT_TOKEN"],
            chat_id=int(env["TELEGRAM_CHAT_ID"]),
            allowed_user_ids=frozenset(
                int(part) for part in env["TELEGRAM_ALLOWED_USER_IDS"].split(",") if part.strip()
            ),
            agent_server_url=env["AGENT_SERVER_URL"],
            session_api_key=Path(key_path).read_text().strip(),
            default_workdir=env.get("DEFAULT_WORKDIR", str(Path.home())),
            db_path=env.get("BOT_DB_PATH", "bot.sqlite3"),
            poll_interval=float(env.get("POLL_INTERVAL", "3")),
            chrome_path=env.get("CHROME_PATH", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            whisper_url=env.get("WHISPER_URL", "http://127.0.0.1:8178/v1"),
        )

    def allows(self, chat_id, user_id):
        return chat_id == self.chat_id and user_id in self.allowed_user_ids
