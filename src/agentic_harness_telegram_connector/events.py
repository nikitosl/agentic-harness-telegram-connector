import difflib

TELEGRAM_LIMIT = 4096

STATUS_NOTICES = {
    "error": "❌ Сессия остановилась с ошибкой",
    "stuck": "⚠️ Агент застрял",
}


def _text(content):
    return "\n".join(part.get("text", "") for part in content if part.get("type") == "text").strip()


def user_text(event):
    """Text of a user message event, or None for any other event."""
    if event.get("kind") == "MessageEvent" and event.get("source") == "user":
        return _text(event["llm_message"]["content"])
    return None


def render_event(event):
    """Return the Telegram text for an agent-server event, or None to skip it."""
    kind = event.get("kind")
    if kind == "MessageEvent" and event.get("source") == "agent":
        text = _text(event["llm_message"]["content"])
        return f"🤖 {text}" if text else None
    if kind == "ActionEvent" and (event.get("action") or {}).get("kind") == "FinishAction":
        return f"✅ {event['action']['message']}"
    if kind == "ConversationStateUpdateEvent" and event.get("key") == "execution_status":
        return STATUS_NOTICES.get(event.get("value"))
    if kind == "ConversationErrorEvent":
        return f"❌ {event['code']}: {event['detail']}"
    return None


def split_text(text, limit=TELEGRAM_LIMIT):
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def render_diff(path, original, modified):
    return "".join(
        difflib.unified_diff(
            (original or "").splitlines(keepends=True),
            (modified or "").splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )
