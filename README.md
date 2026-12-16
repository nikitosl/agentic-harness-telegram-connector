# Agentic Harness Telegram Connector

Control [Agentic Harness UI](https://github.com/nikitosl/agentic-harness-ui) sessions
from Telegram forum topics. One topic maps to one Agent Server conversation, so
the same session can be continued from a phone or from the UI.

This repository is a component of
[Agentic Harness](https://github.com/nikitosl/agentic-harness). It is an
independent community integration, not an official Telegram project.

## Features

- Create a conversation from a new Telegram topic and configure its workspace,
  agent, title, and task before starting it.
- Forward later topic messages to the linked conversation and mirror Canvas
  messages and agent replies back to Telegram, with Markdown rendered as
  Telegram formatting.
- Show the agent's steps and plan as one live message per stretch of work, and
  say when the agent is done, paused, or waiting for a confirmation.
- Offer the UI's reply suggestions as buttons under the agent's last message.
- Send screenshots and other images from agent steps as photos, and a mockup
  the agent names (`.agent/tasks/*/mockups/*.html`) as a PNG rendered by headless
  Chrome plus the HTML file. Photos sent to a topic reach the agent as images;
  files are saved in the session's folder and the agent gets their path.
- Recognise voice messages, audio, and video notes with a local
  OpenAI-compatible speech-to-text server such as whisper.cpp, show the
  recognised text in the topic, and handle it like the same text typed.
- Keep a pinned summary of every topic's session and its status in General,
  and say once when the Agent Server goes away and when it is back.
- Use `/sessions` to attach conversations that do not have a topic yet; finished
  and archived ones are not listed.
- Control a session with `/pause`, `/interrupt`, `/run`, `/model`, and
  `/effort`; see its model, context use, and spend with `/context`; move the
  task to another agent with `/transfer`, as the UI does.
- Answer Claude Code `AskUserQuestion` and Codex `request_user_input` prompts
  through inline buttons when the Agent Server `acp_questions` experiment is
  enabled.
- Detect a stalled Telegram polling connection and exit so a service manager
  can restart the bot.

## Security model

> [!WARNING]
> Telegram users allowed by this bot can send tasks to coding agents with access
> to the configured workspaces. Use a private group, restrict
> `TELEGRAM_ALLOWED_USER_IDS`, protect both API keys, and keep the Agent Server
> on a trusted network. See [SECURITY.md](SECURITY.md).

The current ACP setup may run Claude Code or Codex with action confirmations
bypassed when the Agent Server approves requests. Closing a topic pauses its
conversation; it does not revoke workspace access.
Deleting or archiving a conversation in the UI deletes its topic. Deleting a topic in
Telegram only unlinks it; the conversation keeps running in the UI.

## Requirements

- Python 3.12 or later
- [uv](https://docs.astral.sh/uv/)
- A running Agent Server (started by Agentic Harness UI)
- A Telegram group with forum topics enabled
- `claude` CLI only if free-form session-setting parsing is desired
- An OpenAI-compatible `/audio/transcriptions` server only for voice messages,
  for example `whisper-server --inference-path /v1/audio/transcriptions --convert`
  from whisper.cpp

## Telegram setup

1. Create a bot with [@BotFather](https://t.me/BotFather).
2. Run `/setprivacy` for the bot and choose **Disable**.
3. Create a private group, enable topics, and add the bot.
4. Make the bot an administrator with permission to manage topics and pin
   messages.
5. Run `/setjoingroups` for the bot and choose **Disable**.

## Install

```bash
git clone https://github.com/nikitosl/agentic-harness-telegram-connector.git
cd agentic-harness-telegram-connector
uv sync --all-groups
cp .env.example .env
```

Edit `.env` with the BotFather token, Telegram group ID, allowed user IDs, and
Agent Server URL. Never commit `.env`.

| Variable | Required | Purpose |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | yes | Token issued by BotFather |
| `TELEGRAM_CHAT_ID` | yes | Forum group ID, usually beginning with `-100` |
| `TELEGRAM_ALLOWED_USER_IDS` | yes | Comma-separated Telegram user IDs |
| `AGENT_SERVER_URL` | yes | Agent Server base URL |
| `OH_SESSION_API_KEY_PATH` | no | Session key file; defaults to `~/.openhands/agent-canvas/api-key.txt` |
| `AGENTIC_HARNESS_TELEGRAM_PROJECTS_ROOT` | no | Directory whose child folders may be selected as workspaces; defaults to `~/Documents/programs` |
| `DEFAULT_WORKDIR` | no | Default workspace; defaults to the current user's home directory |
| `BOT_DB_PATH` | no | Topic-to-conversation SQLite database; defaults to `bot.sqlite3` |
| `POLL_INTERVAL` | no | Agent polling interval in seconds; defaults to `3` |
| `WHISPER_URL` | no | Speech-to-text server base URL; defaults to `http://127.0.0.1:8178/v1` |

The Agent Server key is read from its file and is not stored in `.env`.
`HTTPS_PROXY` is honored by the Telegram client when present.

## Run

Run interactively:

```bash
uv run --env-file .env agentic-harness-telegram-connector
```

On macOS, install the included per-user launchd service:

```bash
scripts/service.sh install
scripts/service.sh status
scripts/service.sh restart
scripts/service.sh uninstall
```

The service log is `~/Library/Logs/agentic-harness-telegram-connector.log`. The service uses
`caffeinate -s` to prevent idle sleep while the Mac is on AC power. A closed lid
or explicit sleep still stops connectivity.

## How session setup works

Before `/start`, messages in a new topic are parsed into workspace, agent, and
task settings. The parser invokes `claude -p` in an isolated temporary directory
without user hooks, MCP servers, tools, or session persistence. If parsing fails,
the full message becomes the task. Use `/workdir`, `/agent`, `/clear_task`, or
`/check_start_settings` for explicit control.

## Test

```bash
uv run pytest
```

For a manual smoke test, start the bot, run `/sessions` in the General topic,
attach a session, and confirm that messages flow in both directions. Then create
a new topic, select a workspace, start a short task, and verify `/context`,
`/pause`, and `/run`.

## License

[MIT](LICENSE)
