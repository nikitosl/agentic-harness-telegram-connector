import json

import httpx
import pytest

from agentic_harness_telegram_connector.agent_client import AgentClient, ConversationNotFound


def make_client(handler):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://agent")
    return AgentClient(http)


async def test_create_conversation_uses_profile_and_runs_initial_message():
    seen = {}

    def handler(request):
        seen["key"] = request.headers.get("X-Session-API-Key")
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": "conv-1"})

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="http://agent",
        headers={"X-Session-API-Key": "k"},
    )
    conv = await AgentClient(http).create_conversation("Почини тесты", "/work", "profile-1")

    assert conv["id"] == "conv-1"
    assert seen["key"] == "k"
    assert seen["path"] == "/api/conversations"
    assert seen["body"] == {
        "agent_profile_id": "profile-1",
        "workspace": {"kind": "LocalWorkspace", "working_dir": "/work"},
        "initial_message": {
            "role": "user",
            "content": [{"type": "text", "text": "Почини тесты"}],
            "run": True,
        },
        "tags": {"clientsource": "telegram", "workspace": "/work"},
    }


async def test_events_since_follows_pages_and_filters_by_timestamp():
    calls = []

    def handler(request):
        calls.append(dict(request.url.params))
        if "page_id" not in request.url.params:
            return httpx.Response(200, json={"items": [{"id": "e1"}], "next_page_id": "p2"})
        return httpx.Response(200, json={"items": [{"id": "e2"}], "next_page_id": None})

    events = await make_client(handler).events_since("conv-1", "2026-12-03T10:00:00")

    assert [e["id"] for e in events] == ["e1", "e2"]
    assert calls[0]["timestamp__gte"] == "2026-12-03T10:00:00"
    assert calls[0]["sort_order"] == "TIMESTAMP"
    assert calls[1]["page_id"] == "p2"


async def test_list_profiles_and_send_message():
    requests = []
    profiles = {"profiles": [{"id": "profile-1", "name": "claude-code"}], "active_agent_profile_id": "profile-1"}

    def handler(request):
        requests.append(request)
        if request.url.path == "/api/agent-profiles":
            return httpx.Response(200, json=profiles)
        return httpx.Response(200, json={"success": True})

    client = make_client(handler)
    assert await client.list_profiles() == profiles
    await client.send_message("conv-1", "ещё")

    sent = requests[-1]
    assert sent.url.path == "/api/conversations/conv-1/events"
    assert json.loads(sent.content) == {
        "role": "user",
        "content": [{"type": "text", "text": "ещё"}],
        "run": True,
    }


async def test_missing_conversation_raises_not_found():
    client = make_client(lambda request: httpx.Response(404, json={"detail": "Not Found"}))

    with pytest.raises(ConversationNotFound):
        await client.events_since("gone", None)
    with pytest.raises(ConversationNotFound):
        await client.send_message("gone", "hi")


async def test_switch_model_and_effort():
    requests = []

    def handler(request):
        requests.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"success": True})

    client = make_client(handler)
    await client.switch_model("conv-1", "sonnet")
    await client.switch_effort("conv-1", "high")

    assert requests == [
        ("/api/conversations/conv-1/switch_acp_model", {"model": "sonnet"}),
        ("/api/conversations/conv-1/switch_acp_effort", {"effort": "high"}),
    ]


async def test_respond_elicitation_posts_the_answer():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True})

    await make_client(handler).respond_elicitation("conv-1", "ask-1", "accept", {"question_0": "Redis"})

    assert seen["path"] == "/api/conversations/conv-1/elicitations/ask-1/respond"
    assert seen["body"] == {"action": "accept", "content": {"question_0": "Redis"}}


async def test_respond_elicitation_decline_has_no_content():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True})

    await make_client(handler).respond_elicitation("conv-1", "ask-1", "decline")

    assert seen["body"] == {"action": "decline"}


async def test_messages_carry_images():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "conv-1"})

    client = make_client(handler)
    await client.send_message("conv-1", "Вот", ["data:image/jpeg;base64,AA=="])
    await client.create_conversation("Задача", "/work", "p", ["data:image/png;base64,BB=="])

    image = {"type": "image", "image_urls": ["data:image/jpeg;base64,AA=="]}
    assert bodies[0]["content"] == [{"type": "text", "text": "Вот"}, image]
    assert bodies[1]["initial_message"]["content"][1] == {"type": "image", "image_urls": ["data:image/png;base64,BB=="]}


async def test_user_messages_follow_pages():
    calls = []

    def handler(request):
        calls.append(dict(request.url.params))
        if "page_id" not in request.url.params:
            return httpx.Response(200, json={"items": [{"id": "m1"}], "next_page_id": "p2"})
        return httpx.Response(200, json={"items": [{"id": "m2"}], "next_page_id": None})

    messages = await make_client(handler).user_messages("conv-1")

    assert [m["id"] for m in messages] == ["m1", "m2"]
    assert calls[0]["kind"] == "MessageEvent" and calls[0]["source"] == "user"


async def test_agent_handoff_is_none_on_failure():
    def handler(request):
        if request.url.path.endswith("/agent_handoff"):
            return httpx.Response(500)
        return httpx.Response(200)

    assert await make_client(handler).agent_handoff("conv-1") is None

    def ok(request):
        return httpx.Response(200, json={"markdown": "## Summary"})

    assert await make_client(ok).agent_handoff("conv-1") == "## Summary"


async def test_upload_sends_file_to_path():
    seen = {}

    def handler(request):
        seen["path"] = request.url.params["path"]
        seen["body"] = request.content
        return httpx.Response(200, json={"success": True})

    await make_client(handler).upload("/repo/a.txt", b"data")

    assert seen["path"] == "/repo/a.txt"
    assert b"data" in seen["body"] and b'name="file"' in seen["body"]


async def test_conversation_can_start_without_a_message():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "conv-1"})

    await make_client(handler).create_conversation(None, "/work", "p")

    assert "initial_message" not in bodies[0]
