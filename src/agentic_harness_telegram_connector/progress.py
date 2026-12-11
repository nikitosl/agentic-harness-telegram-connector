from dataclasses import dataclass, field
from datetime import datetime

# Recent steps listed under the progress line; older ones are only counted.
SHOWN_STEPS = 15
TELEGRAM_LIMIT = 4096
TITLE_LIMIT = 80
STEP_ICONS = {"completed": "✓", "failed": "✗"}
PLAN_ICONS = {"completed": "☑", "in_progress": "▶"}


def plural(n, one, few, many):
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _utf16(text):
    return len(text.encode("utf-16-le")) // 2


def _cut(text):
    return text if len(text) <= TITLE_LIMIT else text[: TITLE_LIMIT - 1] + "…"


def _title(event):
    lines = (event.get("title") or "").strip().splitlines()
    return _cut(lines[0] if lines else "")


def _duration(start, end):
    seconds = int((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
    return f"{seconds} с" if seconds < 60 else f"{round(seconds / 60)} мин"


@dataclass
class Progress:
    """A stretch of agent steps shown as one Telegram message that is edited in place."""

    started: str
    steps: dict = field(default_factory=dict)  # tool_call_id -> [title, status]
    current: str = ""
    message_id: int | None = None
    edited_at: float = 0.0
    dirty: bool = False

    def add(self, event):
        title = _title(event)
        known = self.steps.setdefault(event.get("tool_call_id"), [title, None])
        known[0] = title or known[0]
        known[1] = event.get("status")
        self.current = known[0]
        self.dirty = True

    def render(self, plan, ended=None, turn_over=False):
        """Message text and entities: a headline, then the plan and recent steps in a collapsed quote."""
        count = len(self.steps)
        steps = f"{count} {plural(count, 'шаг', 'шага', 'шагов')}"
        if ended is None:
            head = f"⏳ Работает · {steps} · сейчас: "
            current = self.current
        else:
            head = f"✅ {steps} · {_duration(self.started, ended)}" if turn_over else f"✓ {steps}"
            current = ""
        lines = [f"{PLAN_ICONS.get(e.get('status'), '◻')} {_cut(e.get('content', ''))}" for e in plan]
        if lines:
            lines.append("")
        shown = list(self.steps.values())[-SHOWN_STEPS:]
        if count > len(shown):
            lines.append(f"… ещё {count - len(shown)}")
        lines += [f"{STEP_ICONS.get(status, '⏳')} {title}" for title, status in shown]
        headline = head + current
        # A long plan must not push the message over Telegram's limit: the oldest lines go first.
        while lines and _utf16(headline) + 1 + _utf16("\n".join(lines)) > TELEGRAM_LIMIT:
            lines.pop(0)
        body = "\n".join(lines)
        entities = []
        if current:
            entities.append({"type": "code", "offset": _utf16(head), "length": _utf16(current)})
        entities.append({"type": "expandable_blockquote", "offset": _utf16(headline) + 1, "length": _utf16(body)})
        return f"{headline}\n{body}", entities
