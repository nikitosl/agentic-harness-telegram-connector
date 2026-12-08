import asyncio
import os

import pytest

from agentic_harness_telegram_connector.settings_parser import (
    extract_json,
    list_projects,
    parse,
    resolve_projects_root,
    run,
)


def test_extract_json_from_fenced_reply():
    reply = 'Вот:\n```json\n{"workdir": "/p/demo-project", "agent": "codex", "task": "x"}\n```'
    assert extract_json(reply) == {"workdir": "/p/demo-project", "agent": "codex", "task": "x"}


def test_extract_json_rejects_garbage():
    assert extract_json("не знаю") is None
    assert extract_json("{broken") is None


def test_list_projects_skips_files_and_hidden(tmp_path):
    (tmp_path / "demo-project").mkdir()
    (tmp_path / ".cache").mkdir()
    (tmp_path / "notes.txt").write_text("x")

    assert list_projects(tmp_path) == [str(tmp_path / "demo-project")]


def test_projects_root_can_be_overridden_from_the_environment(tmp_path):
    assert resolve_projects_root(
        {"AGENTIC_HARNESS_TELEGRAM_PROJECTS_ROOT": str(tmp_path)}
    ) == tmp_path


async def test_parse_sends_projects_and_agents_to_claude(tmp_path):
    (tmp_path / "demo-project").mkdir()
    calls = []

    async def fake_run(*args, env=None, cwd=None, timeout=None):
        calls.append((args, env))
        return '{"workdir": null, "agent": "codex", "task": "почини тесты"}'

    result = await parse("кодекс почини тесты", ["claude-code", "codex"], run=fake_run, projects_root=tmp_path)

    assert result == {"workdir": None, "agent": "codex", "task": "почини тесты"}
    args, env = calls[0]
    assert args[:2] == ("claude", "-p")
    prompt = args[-1]
    assert "кодекс почини тесты" in prompt
    assert str(tmp_path / "demo-project") in prompt and "codex" in prompt
    assert "CLAUDECODE" not in env


async def test_run_kills_process_on_timeout(tmp_path):
    pid_file = tmp_path / "pid"
    with pytest.raises(TimeoutError):
        await run("sh", "-c", f"echo $$ > {pid_file}; exec sleep 30", timeout=0.5)

    await asyncio.sleep(0.1)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
