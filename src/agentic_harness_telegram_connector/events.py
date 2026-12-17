import base64
import re
from urllib.parse import urlsplit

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
    entities = [e for e in entities if e.type != "text_link" or _link_ok(e.url)]
    return [
        (chunk, [entity.to_dict() for entity in chunk_entities])
        for chunk, chunk_entities in telegramify_markdown.split_entities(text, entities, limit)
    ]


def _link_ok(url):
    """Telegram rejects the whole message when a link is not a web address, e.g. a local file path."""
    try:
        parts = urlsplit(url)
        scheme, host = parts.scheme.lower(), parts.hostname
    except ValueError:
        return False
    return scheme in ("tg", "mailto") or (scheme in ("http", "https") and bool(host))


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


PROVIDER_NAMES = {"claude": ("Claude", "Claude Code"), "codex": ("Codex", "Codex"), "opencode": ("OpenCode", "OpenCode")}
PLAN_NAMES = ["enterprise", "business", "team", "max", "pro", "plus", "bifrost"]
LIMIT_ERRORS = {
    "not_signed_in": "войдите в {app}",
    "expired": "вход истёк — откройте {app}",
    "rate_limited": "сервис лимитов просит подождать, попробуйте позже",
    "no_key": "в настройках {app} нет ключа",
}
WINDOW_NAMES = {"five_hour": "5 часов", "weekly_all_models": "Неделя", "weekly": "Неделя",
                "requests": "Запросы", "tokens": "Токены"}


def _span(seconds):
    for size, unit in ((86400, "дн"), (3600, "ч"), (60, "мин")):
        if seconds >= size:
            return f"{round(seconds / size)} {unit}"
    return f"{max(seconds, 0)} с"


def _plan(raw):
    words = re.split(r"[_\s-]+", (raw or "").lower())
    plan = next((name for name in PLAN_NAMES if name in words), None)
    return plan.capitalize() if plan else None


def limits_text(limits, now):
    """The session agent's subscription limits: percent used and time to reset per window."""
    if not limits:
        return "Лимиты: агент сессии неизвестен"
    name, app = PROVIDER_NAMES.get(limits["id"], (limits["id"], limits["id"]))
    if limits.get("error"):
        reason = LIMIT_ERRORS.get(limits["error"], "недоступны").format(app=app)
        return f"Лимиты {name}: {reason}"
    plan = _plan(limits.get("plan"))
    lines = [f"Лимиты {name}{f' ({plan})' if plan else ''}:"]
    for window in limits.get("windows") or []:
        label = WINDOW_NAMES.get(window["kind"], window["kind"])
        if window.get("period"):
            label += f" за {_span(window['period'])}"
        reset = _span(round((window["resetsAt"] - now) / 1000))
        lines.append(f"{label}: {round(window['usedPercent'])}% · сброс через {reset}")
    if len(lines) == 1:
        lines.append("нет данных")
    return "\n".join(lines)


def context_text(conv, limits, now):
    """What /context shows: model, effort, how full the context window is, and the agent's limits."""
    usages = list(((conv.get("stats") or {}).get("usage_to_metrics") or {}).values())
    lines = [
        "📊 Контекст",
        f"Модель: {conv.get('current_model_id') or '—'} · effort: {conv.get('current_effort') or '—'}",
    ]
    tokens = [m.get("accumulated_token_usage") or {} for m in usages]
    window = max((t.get("context_window") or 0 for t in tokens), default=0)
    if window:
        used = max(t.get("per_turn_token") or 0 for t in tokens)
        lines.append(f"Контекст: {_amount(used)} из {_amount(window)} ({round(100 * used / window)}%)")
    lines.append(limits_text(limits, now))
    return "\n".join(lines)
