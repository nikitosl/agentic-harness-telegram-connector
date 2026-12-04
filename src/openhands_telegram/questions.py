"""An ACP agent's form question (ACPElicitationRequestEvent) as Telegram messages.

The form is a flat JSON Schema: a `string` with `oneOf` options (pick one), an
`array` with `items.anyOf` options (pick several), or a free-text `string`.
Each question with options becomes one message; a free-text field right after
it (Claude Code's "Other", Codex's note) is its own-words answer, given by
replying to that message. A free-text field on its own is a question of its own.
"""

import re

SKIP = "Пропустить"
DONE = "Готово"
# Room the previews may take in one message; Telegram allows 4096 characters.
PREVIEW_LIMIT = 3000


def _preview(option):
    preview = ((option.get("_meta") or {}).get("_claude/askUserQuestionOption") or {}).get("preview")
    return preview if isinstance(preview, str) and preview.strip() else None


def _options(options):
    return [
        {"value": o["const"], "label": o.get("title") or o["const"], "description": o.get("description")}
        | ({"preview": _preview(o)} if _preview(o) else {})
        for o in options
    ]


def parse_groups(schema):
    groups = []
    for name, prop in (schema.get("properties") or {}).items():
        title, description = prop.get("title"), prop.get("description")
        if (prop.get("_meta") or {}).get("codex"):
            # Codex puts the question in `title` and a short header in `description`.
            title, description = description, title
        base = {"title": title, "description": description, "text_field": None}
        if prop.get("type") == "string" and prop.get("oneOf"):
            groups.append({**base, "kind": "single", "field": name, "options": _options(prop["oneOf"])})
        elif prop.get("type") == "array" and (prop.get("items") or {}).get("anyOf"):
            groups.append({**base, "kind": "multi", "field": name, "options": _options(prop["items"]["anyOf"])})
        elif groups and groups[-1]["kind"] != "text" and groups[-1]["text_field"] is None:
            groups[-1]["text_field"] = name
        else:
            groups.append({**base, "kind": "text", "field": None, "options": [], "text_field": name})
    return groups


def split_question(text):
    """Text ending in a question, split into the sentences before it and the question (as Canvas does)."""
    trimmed = text.strip()
    if not re.search(r"\?[\"»”')]*$", trimmed):
        return None, text
    ends = [m for m in re.finditer(r"[.!?…][\"»”')]*\s+", trimmed) if trimmed[m.end()].isupper()]
    if not ends:
        return None, text
    cut = ends[-1].end()
    return trimmed[:cut].strip(), trimmed[cut:]


def render_group(message, groups, index):
    group = groups[index]
    header = "❓ " + (group["title"] or "Вопрос")
    if len(groups) > 1:
        header += f" ({index + 1}/{len(groups)})"
    # The question's context, then option previews (a DoD, a mockup), then the question itself.
    context, question = split_question(group["description"] or message)
    previews = [o for o in group["options"] if o.get("preview")]
    lines = [context + "\n"] if context else []
    for o in previews:
        limit = PREVIEW_LIMIT // len(previews)
        text = o["preview"] if len(o["preview"]) <= limit else o["preview"][:limit] + "…"
        lines += [f"«{o['label']}»:", text + "\n"]
    lines += [header, question]
    lines += [f"• {o['label']} — {o['description']}" if o["description"] else f"• {o['label']}" for o in group["options"]]
    if group["kind"] == "multi":
        lines.append("(можно несколько)")
    if group["kind"] == "text":
        lines.append("✍️ Ответьте на это сообщение текстом.")
    elif group["text_field"]:
        lines.append("Свой вариант — ответьте на это сообщение текстом.")
    return "\n".join(line for line in lines if line)


def group_buttons(qid, groups, index, answers, last):
    group = groups[index]
    rows = []
    if group["options"]:
        picked = answers.get(group["field"]) or []
        rows.append(
            [
                (("✓ " if group["kind"] == "multi" and o["value"] in picked else "") + o["label"], f"q:{qid}:{index}:{i}")
                for i, o in enumerate(group["options"])
            ]
        )
    if group["kind"] == "multi":
        rows.append([(DONE, f"qd:{qid}:{index}")])
    if last:
        rows.append([(SKIP, f"qs:{qid}")])
    return rows


def answer_text(group, answers):
    """The group's answer as shown: own words win over a picked option."""
    for name in (group["text_field"], group["field"]):
        value = answers.get(name) if name else None
        if value:
            return ", ".join(value) if isinstance(value, list) else str(value)
    return ""


def build_content(answers):
    return {name: value for name, value in answers.items() if value}
