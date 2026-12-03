# Security policy

## Supported versions

Security fixes currently target the latest commit on the default branch.

## Reporting a vulnerability

Use GitHub's private **Report a vulnerability** flow when it is available for
this repository. Do not include undisclosed vulnerabilities, bot tokens,
session keys, chat IDs, user IDs, conversation content, or logs in a public
issue. If private reporting is unavailable, open an issue asking the maintainer
to establish a private contact channel without including vulnerability details.

## Deployment assumptions

The bot can send instructions to coding agents that operate on the configured
workspace. Restrict the Telegram group and `TELEGRAM_ALLOWED_USER_IDS`, keep the
Agent Server on a trusted network, protect both tokens, and review the Agent
Server permission mode before use. Treat Telegram messages as commands with the
same impact as local access to the configured agent.
