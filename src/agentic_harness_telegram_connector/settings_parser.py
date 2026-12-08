"""Parse a free-form (often dictated) message into session settings with `claude -p`."""

import asyncio
import json
import os
import re
import tempfile
from pathlib import Path

def resolve_projects_root(env):
    configured = env.get("AGENTIC_HARNESS_TELEGRAM_PROJECTS_ROOT")
    return Path(configured).expanduser() if configured else Path.home() / "Documents" / "programs"


PROJECTS_ROOT = resolve_projects_root(os.environ)
TIMEOUT = 120
# A hung `claude -p` (seen when the proxy stalls) must not hold the bot for long:
# on failure the whole message simply becomes the task.
PARSE_TIMEOUT = 45

PROMPT = """Пользователь описал (часто надиктовал) настройки сессии агента-программиста. Разбери текст.

Доступные агенты: {agents}
Проекты (папки): {projects}

Верни только JSON без пояснений:
{{"workdir": <путь из списка проектов или null>, "agent": <имя агента из списка или null>,
"task": <сама задача без фраз про папку и агента, или null>}}

Английские названия часто записаны по-русски и искажены диктовкой: «кодекс» — codex,
«клод» — claude-code, «опенкод» — opencode, «демо проект» — demo-project, «веб вики энджин» — web-wiki-engine.
Сопоставляй проект по звучанию с именем папки и выбирай точное совпадение, а не папку с похожим префиксом.
Не выдумывай папки и агентов, которых нет в списках.

Текст: {text}"""


async def run(*args, env=None, cwd=None, timeout=TIMEOUT):
    process = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=env, cwd=cwd,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise
    if process.returncode:
        raise RuntimeError(f"{args[0]} exited with {process.returncode}: {stderr.decode()[-500:]}")
    return stdout.decode()


def list_projects(root):
    root = Path(root)
    return sorted(str(p) for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))


def extract_json(reply):
    match = re.search(r"\{.*\}", reply, re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


async def parse(text, agent_names, run=run, projects_root=PROJECTS_ROOT):
    prompt = PROMPT.format(
        agents=", ".join(agent_names), projects=", ".join(list_projects(projects_root)), text=text
    )
    # Isolated headless call: no user hooks or MCP servers, no tools, nothing saved.
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    with tempfile.TemporaryDirectory() as tmp:
        reply = await run(
            "claude", "-p", "--setting-sources", "project", "--tools", "", "--strict-mcp-config",
            "--no-session-persistence", "--model", "haiku", prompt,
            env=env, cwd=tmp, timeout=PARSE_TIMEOUT,
        )
    return extract_json(reply)
