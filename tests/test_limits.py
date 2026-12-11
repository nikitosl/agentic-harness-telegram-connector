import stat

from agentic_harness_telegram_connector.limits import load_limits


def fake_node(tmp_path, output):
    node = tmp_path / "node"
    node.write_text(f"#!/bin/sh\ncat <<'OUT'\n{output}\nOUT\n")
    node.chmod(node.stat().st_mode | stat.S_IEXEC)
    return str(node)


async def test_limits_come_from_the_script(tmp_path):
    node = fake_node(tmp_path, '{"providers": [{"id": "claude", "plan": "max", "windows": []}]}')

    assert await load_limits(node) == [{"id": "claude", "plan": "max", "windows": []}]


async def test_broken_script_output_means_unavailable(tmp_path):
    assert await load_limits(fake_node(tmp_path, "oops")) == []
    assert await load_limits(str(tmp_path / "missing")) == []
