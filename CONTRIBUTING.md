# Contributing

Thank you for improving OpenHands Telegram.

## Development setup

```bash
git clone https://github.com/nikitosl/openhands-telegram.git
cd openhands-telegram
uv sync --all-groups
uv run pytest
```

Use a feature branch and keep each change focused. Behavioral changes require a
failing test first. Do not commit `.env`, API keys, Telegram identifiers,
SQLite databases, virtual environments, or captured conversation content.

Before opening a pull request, run the full test suite and describe manual
Telegram or Agent Server verification that could not be automated.
