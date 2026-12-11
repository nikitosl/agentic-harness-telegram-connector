import base64
import re

import telegramify_markdown

TELEGRAM_LIMIT = 4096

STATUS_NOTICES = {
    "finished": "✅ Готово — ждёт вас",
    "paused": "⏸ На паузе",
    "waiting_for_confirmation": "🙋 Ждёт подтверждения",
    "error": "❌ Сессия остановилась с ошибкой",
    "stuck": "⚠️ Агент застрял",
}

# Agents keep UI mockups under `.agent/tasks/<task>/mockups/`, as the UI expects.
_PATH_CHAR = r"[^\s`'\"()\[\]<>]"
MOCKUP_PATH = re.compile(rf"(?:{_PATH_CHAR}*/)?\.agent/tasks/{_PATH_CHAR}+?/mockups/{_PATH_CHAR}+?\.html?\b")


def _text(content):
    return "\n".join(part.get("text", "") for part in content if part.get("type") == "text").strip()


def user_text(event):
    """Text of a user message event, or None for any other event."""
    if event.get("kind") == "MessageEvent" and event.get("source") == "user":
        return _text(event["llm_message"]["content"])
    return None


def agent_text(event):
    """Text of an agent message event, or None for any other event."""
    if event.get("kind") == "MessageEvent" and event.get("source") == "agent":
        return _text(event["llm_message"]["content"])
    return None


def render_event(event):
    """Return the Telegram text for an agent-server event, or None to skip it."""
    kind = event.get("kind")
    text = agent_text(event)
    if text:
        return f"🤖 {text}"
    if kind == "ActionEvent" and (event.get("action") or {}).get("kind") == "FinishAction":
        return f"✅ {event['action']['message']}"
    if kind == "ConversationStateUpdateEvent" and event.get("key") == "execution_status":
        return STATUS_NOTICES.get(event.get("value"))
    if kind == "ConversationErrorEvent":
        return f"❌ {event['code']}: {event['detail']}"
    return None


def format_markdown(markdown, limit=TELEGRAM_LIMIT):
    """Agent Markdown as Telegram messages: (text, entities) pairs, each within the length limit."""
    text, entities = telegramify_markdown.convert(markdown)
    return [
        (chunk, [entity.to_dict() for entity in chunk_entities])
        for chunk, chunk_entities in telegramify_markdown.split_entities(text, entities, limit)
    ]


def tool_images(event):
    """Images an agent step returned (screenshots, image files it opened)."""
    if event.get("kind") != "ACPToolCallEvent" or event.get("status") != "completed":
        return []
    return [
        base64.b64decode(item["content"]["data"])
        for item in event.get("content") or []
        if (item.get("content") or {}).get("type") == "image"
    ]


def find_mockups(text):
    """Mockup HTML paths mentioned in an agent message, in order, without repeats."""
    return list(dict.fromkeys(MOCKUP_PATH.findall(text or "")))


def _amount(n):
    for size, suffix in ((1_000_000, "M"), (1_000, "k")):
        if n >= size:
            return f"{n / size:.1f}".removesuffix(".0") + suffix
    return str(n)


def context_text(conv):
    """What /context shows: model, effort, how full the context window is, and the session's spend."""
    usages = [m for m in ((conv.get("stats") or {}).get("usage_to_metrics") or {}).values()]
    lines = [
        "📊 Контекст",
        f"Модель: {conv.get('current_model_id') or '—'} · effort: {conv.get('current_effort') or '—'}",
    ]
    if not usages:
        return "\n".join([*lines, "Расход: нет данных"])
    tokens = [m.get("accumulated_token_usage") or {} for m in usages]
    used = max(t.get("per_turn_token") or 0 for t in tokens)
    window = max(t.get("context_window") or 0 for t in tokens)
    if window:
        lines.append(f"Контекст: {_amount(used)} из {_amount(window)} ({round(100 * used / window)}%)")
    total = sum(
        t.get(key) or 0
        for t in tokens
        for key in ("prompt_tokens", "completion_tokens", "cache_read_tokens", "cache_write_tokens")
    )
    cost = sum(m.get("accumulated_cost") or 0 for m in usages)
    lines.append(f"Расход сессии: ${cost:.2f} · {_amount(total)} токенов")
    return "\n".join(lines)
