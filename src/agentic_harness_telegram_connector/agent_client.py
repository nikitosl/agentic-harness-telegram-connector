import logging

log = logging.getLogger(__name__)


class ConversationNotFound(Exception):
    """The conversation was deleted on the agent-server."""


def _check(response):
    if response.status_code == 404 and "/api/conversations/" in response.url.path:
        raise ConversationNotFound(response.url.path)
    response.raise_for_status()


# The server may build its session summary tool first (as the UI allows for).
HANDOFF_TIMEOUT = 150


def _content(text, images):
    content = [{"type": "text", "text": text}]
    if images:
        content.append({"type": "image", "image_urls": images})
    return content


class AgentClient:
    """Thin async wrapper over the Agent Server REST API."""

    def __init__(self, http):
        self.http = http

    async def _get(self, path, **params):
        response = await self.http.get(path, params=params)
        _check(response)
        return response.json()

    async def _post(self, path, body=None):
        response = await self.http.post(path, json=body)
        _check(response)
        return response.json()

    async def list_profiles(self):
        return await self._get("/api/agent-profiles")

    async def create_conversation(self, text, workdir, profile_id, images=None):
        """A new session; it starts working on `text` at once, or waits for a message when text is None."""
        body = {
            "agent_profile_id": profile_id,
            "workspace": {"kind": "LocalWorkspace", "working_dir": workdir},
            "tags": {"clientsource": "telegram", "workspace": workdir},
        }
        if text is not None:
            body["initial_message"] = {"role": "user", "content": _content(text, images), "run": True}
        return await self._post("/api/conversations", body)

    async def set_title(self, cid, title):
        response = await self.http.patch(f"/api/conversations/{cid}", json={"title": title[:200]})
        _check(response)

    async def send_message(self, cid, text, images=None):
        await self._post(
            f"/api/conversations/{cid}/events",
            {"role": "user", "content": _content(text, images), "run": True},
        )

    async def upload(self, path, data):
        response = await self.http.post("/api/file/upload", params={"path": path}, files={"file": data})
        _check(response)

    async def respond_elicitation(self, cid, request_id, action, content=None):
        body = {"action": action} if content is None else {"action": action, "content": content}
        await self._post(f"/api/conversations/{cid}/elicitations/{request_id}/respond", body)

    async def pause(self, cid):
        await self._post(f"/api/conversations/{cid}/pause")

    async def interrupt(self, cid):
        await self._post(f"/api/conversations/{cid}/interrupt")

    async def run(self, cid):
        await self._post(f"/api/conversations/{cid}/run")

    async def switch_model(self, cid, model):
        await self._post(f"/api/conversations/{cid}/switch_acp_model", {"model": model})

    async def switch_effort(self, cid, effort):
        await self._post(f"/api/conversations/{cid}/switch_acp_effort", {"effort": effort})

    async def list_conversations(self):
        page = await self._get("/api/conversations/search", limit=100, sort_order="UPDATED_AT_DESC")
        return page["items"]

    async def get_conversation(self, cid):
        return await self._get(f"/api/conversations/{cid}")

    async def events_since(self, cid, ts):
        params = {"sort_order": "TIMESTAMP", "limit": 100}
        if ts:
            params["timestamp__gte"] = ts
        return await self._all_events(cid, params)

    async def user_messages(self, cid):
        return await self._all_events(
            cid, {"kind": "MessageEvent", "source": "user", "sort_order": "TIMESTAMP", "limit": 100}
        )

    async def _all_events(self, cid, params):
        events = []
        while True:
            page = await self._get(f"/api/conversations/{cid}/events/search", **params)
            events.extend(page["items"])
            if not page.get("next_page_id"):
                return events
            params["page_id"] = page["next_page_id"]

    async def last_event_ts(self, cid):
        page = await self._get(
            f"/api/conversations/{cid}/events/search", sort_order="TIMESTAMP_DESC", limit=1
        )
        return page["items"][0]["timestamp"] if page["items"] else None

    async def agent_handoff(self, cid):
        """The server's summary of the session for another agent, or None when it has none."""
        try:
            response = await self.http.get(f"/api/conversations/{cid}/agent_handoff", timeout=HANDOFF_TIMEOUT)
            _check(response)
            markdown = response.json().get("markdown")
        except Exception:
            log.warning("No session summary for %s", cid, exc_info=True)
            return None
        return markdown if isinstance(markdown, str) and markdown.strip() else None
