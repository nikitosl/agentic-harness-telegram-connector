import logging
import os

import httpx

from .agent_client import ConversationNotFound
from .events import TELEGRAM_LIMIT, render_diff, render_event, split_text, user_text
from .questions import answer_text, build_content, group_buttons, parse_groups, render_group

log = logging.getLogger(__name__)

GENERAL_HINT = "Создайте тему, чтобы начать новую сессию. /sessions — подключить существующую."
TOPIC_PROMPT = (
    "Новая сессия. Опишите задачу текстом или голосом.\n"
    "Папка: {workdir} (/workdir <путь> — сменить)\n"
    "Агент: {agent} (/agent — выбрать)\n"
    "/check_start_settings — проверить, /start — запустить"
)
NOT_BOUND = "В этой теме ещё нет сессии — опишите задачу и запустите её: /start."
START_NEEDS_TASK = "Сначала опишите задачу текстом или голосом."
ALREADY_RUNNING = "Сессия уже запущена."
# One row of buttons under every settings message; each runs the command it names.
SETTINGS_BUTTONS = [
    [
        ("▶️ Запустить", "do:start"),
        ("🔍 Проверить настройки", "do:check_start_settings"),
        ("🧹 Очистить задачу", "do:clear_task"),
    ]
]
BUTTON_COMMANDS = {"start", "check_start_settings", "clear_task"}
AGENT_LOCKED = "Сессия уже запущена — агента сменить нельзя. Создайте новую тему."
NOT_SWITCHABLE = "{what} можно сменить, когда сессия работает."
CALLBACK_DATA_LIMIT = 64
STATUS_ICONS = {"running": "🟢", "idle": "⚪️", "paused": "⏸", "finished": "✅", "error": "❌", "stuck": "⚠️"}
QUESTION_CLOSED = "Вопрос уже закрыт."
QUESTION_ENDINGS = {"decline": "⏭ Пропущено", "cancel": "⊘ Вопрос отменён"}


class TopicNotFound(Exception):
    """The forum topic was deleted in Telegram."""


async def with_receipt(react, action):
    """Mark an incoming message 👀 at once and 👌 once the action succeeded."""

    async def safe_react(emoji):
        try:
            await react(emoji)
        except Exception:
            log.warning("Could not set reaction %s", emoji, exc_info=True)

    await safe_react("👀")
    await action()
    await safe_react("👌")


class Bridge:
    """Telegram-agnostic logic: one forum topic is one agent-server conversation."""

    def __init__(self, agent, store, tg, default_workdir, parse=None):
        self.agent = agent
        self.store = store
        self.tg = tg
        self.default_workdir = default_workdir
        self.parse = parse
        # Texts the bot itself sent to each conversation: their user-message events
        # are echoes and must not come back to the topic. Other user messages were
        # written in Canvas and are shown.
        self.sent_texts = {}

    async def topic_created(self, thread_id, title):
        self.store.add_pending(thread_id, title, self.default_workdir)
        profiles = await self.agent.list_profiles()
        agent = self._profile_name(profiles, profiles["active_agent_profile_id"])
        await self.tg.send(thread_id, TOPIC_PROMPT.format(workdir=self.default_workdir, agent=agent))

    async def topic_closed(self, thread_id):
        topic = self.store.get(thread_id)
        if topic and topic.conversation_id:
            await self.agent.pause(topic.conversation_id)

    async def text(self, thread_id, text, reply_to=None):
        if thread_id is None:
            await self.tg.send(None, GENERAL_HINT)
            return
        if reply_to is not None and await self._answer_by_reply(thread_id, reply_to, text):
            return
        if await self._send_to_session(thread_id, text):
            return
        await self._apply_settings_text(thread_id, text)

    async def _send_to_session(self, thread_id, text):
        """Send text to the topic's session; False when the topic has none (any more)."""
        topic = self.store.get(thread_id)
        if not (topic and topic.conversation_id):
            return False
        try:
            await self.agent.send_message(topic.conversation_id, text)
            self.sent_texts.setdefault(topic.conversation_id, []).append(text.strip())
            return True
        except ConversationNotFound:
            await self._session_deleted(thread_id)
            return True

    async def _apply_settings_text(self, thread_id, text):
        profiles = await self.agent.list_profiles()
        try:
            parsed = await self.parse(text, [p["name"] for p in profiles["profiles"]])
        except Exception:
            log.warning("Parsing session settings failed", exc_info=True)
            parsed = None
        notes = []
        if not parsed:
            self.store.append_task(thread_id, text, self.default_workdir)
            notes.append("Не удалось разобрать — весь текст добавлен в задачу.")
        else:
            if not self.store.get(thread_id):
                self.store.add_pending(thread_id, None, self.default_workdir)
            if parsed.get("workdir"):
                path = self._resolve(parsed["workdir"])
                if path:
                    self.store.set_workdir(thread_id, path)
                else:
                    notes.append(f"Папка не найдена: {parsed['workdir']}")
            if parsed.get("agent"):
                match = next(
                    (p for p in profiles["profiles"] if p["name"].lower() == parsed["agent"].lower()), None
                )
                if match:
                    self.store.set_profile(thread_id, match["id"], match["name"])
                else:
                    notes.append(f"Агент не найден: {parsed['agent']}")
            if parsed.get("task"):
                self.store.append_task(thread_id, parsed["task"], self.default_workdir)
        await self._show_settings(thread_id, notes)

    def _resolve(self, path):
        path = os.path.join(self.default_workdir, os.path.expanduser(path))
        return path if os.path.isdir(path) else None

    async def _show_settings(self, thread_id, notes=()):
        topic = self.store.get(thread_id)
        if topic and topic.profile_id:
            agent = topic.profile_name
        else:
            profiles = await self.agent.list_profiles()
            agent = self._profile_name(profiles, profiles["active_agent_profile_id"])
        lines = [f"⚠️ {note}" for note in notes] + [
            "Сессия будет запущена так:",
            f"Агент: {agent}",
            f"Папка: {(topic and topic.workdir) or self.default_workdir}",
            f"Название: {(topic and topic.title) or 'автоматически'}",
            "Задача:",
            (topic and topic.task) or "— не задана",
        ]
        await self.tg.send(thread_id, "\n".join(lines), buttons=SETTINGS_BUTTONS)

    async def _start(self, thread_id, topic):
        if topic and topic.conversation_id:
            await self.tg.send(thread_id, ALREADY_RUNNING)
            return
        if not (topic and topic.task):
            await self.tg.send(thread_id, START_NEEDS_TASK)
            return
        workdir = topic.workdir or self.default_workdir
        if topic.profile_id:
            profile_id, agent_name = topic.profile_id, topic.profile_name
        else:
            profiles = await self.agent.list_profiles()
            profile_id = profiles["active_agent_profile_id"]
            agent_name = self._profile_name(profiles, profile_id)
        conv = await self.agent.create_conversation(topic.task, workdir, profile_id)
        self.sent_texts.setdefault(conv["id"], []).append(topic.task.strip())
        if topic.title:
            await self.agent.set_title(conv["id"], topic.title)
        self.store.bind(thread_id, conv["id"])
        self.store.clear_task(thread_id)
        await self.tg.send(thread_id, f"🚀 Сессия {conv['id']} запущена · {agent_name} · {workdir}")

    @staticmethod
    def _profile_name(profiles, profile_id):
        return next((p["name"] for p in profiles["profiles"] if p["id"] == profile_id), profile_id)

    async def command(self, thread_id, name, arg=""):
        if name == "sessions":
            await self._sessions()
            return
        if thread_id is None:
            await self.tg.send(None, GENERAL_HINT)
            return
        topic = self.store.get(thread_id)
        if name == "workdir":
            await self._workdir(thread_id, topic, arg)
            return
        if name == "agent":
            await self._agent_picker(thread_id, topic)
            return
        if name == "start":
            await self._start(thread_id, topic)
            return
        if name == "check_start_settings":
            await self._show_settings(thread_id)
            return
        if name == "clear_task":
            self.store.clear_task(thread_id)
            await self.tg.send(thread_id, "🧹 Задача очищена.")
            return
        if not (topic and topic.conversation_id):
            await self.tg.send(thread_id, NOT_BOUND)
            return
        cid = topic.conversation_id
        if name == "diff":
            await self._diff(thread_id, cid)
        elif name in ("pause", "interrupt", "run"):
            await getattr(self.agent, name)(cid)
            await self.tg.send(thread_id, f"👌 {name}")
        elif name == "model":
            await self._model_picker(thread_id, cid)
        elif name == "effort":
            await self._effort_picker(thread_id, cid)

    async def callback(self, thread_id, data):
        kind, value = data.split(":", 1)
        if kind == "open":
            await self.open_topic(value)
            return
        if kind == "do" and value in BUTTON_COMMANDS:
            await self.command(thread_id, value)
            return
        if kind in ("q", "qd", "qs"):
            await self._question_button(thread_id, kind, value)
            return
        topic = self.store.get(thread_id)
        if kind == "agent":
            await self._choose_agent(thread_id, topic, value)
            return
        if not (topic and topic.conversation_id):
            await self.tg.send(thread_id, NOT_BOUND)
            return
        if kind == "model":
            await self.agent.switch_model(topic.conversation_id, value)
            await self.tg.send(thread_id, f"✅ Модель: {value}")
        elif kind == "effort":
            await self.agent.switch_effort(topic.conversation_id, value)
            await self.tg.send(thread_id, f"✅ Effort: {value}")

    async def _agent_picker(self, thread_id, topic):
        if topic and topic.conversation_id:
            await self.tg.send(thread_id, AGENT_LOCKED)
            return
        profiles = await self.agent.list_profiles()
        current = (topic and topic.profile_id) or profiles["active_agent_profile_id"]
        buttons = [
            (p["name"] + (" ✓" if p["id"] == current else ""), f"agent:{p['id']}") for p in profiles["profiles"]
        ]
        await self.tg.send(thread_id, "Выберите агента:", buttons=buttons)

    async def _choose_agent(self, thread_id, topic, profile_id):
        if topic and topic.conversation_id:
            await self.tg.send(thread_id, AGENT_LOCKED)
            return
        name = self._profile_name(await self.agent.list_profiles(), profile_id)
        if not topic:
            self.store.add_pending(thread_id, None, self.default_workdir)
        self.store.set_profile(thread_id, profile_id, name)
        await self.tg.send(thread_id, f"🤖 Агент: {name}")

    async def _model_picker(self, thread_id, cid):
        conv = await self.agent.get_conversation(cid)
        options = [(m["model_id"], m["model_id"]) for m in conv.get("available_models") or []]
        await self._picker(thread_id, conv, "model", "Модель", options, conv.get("current_model_id"))

    async def _effort_picker(self, thread_id, cid):
        conv = await self.agent.get_conversation(cid)
        options = [(e["name"], e["value"]) for e in conv.get("available_efforts") or []]
        await self._picker(thread_id, conv, "effort", "Effort", options, conv.get("current_effort"))

    async def _picker(self, thread_id, conv, kind, what, options, current):
        buttons = [
            (label + (" ✓" if value == current else ""), f"{kind}:{value}")
            for label, value in options
            if len(f"{kind}:{value}".encode()) <= CALLBACK_DATA_LIMIT
        ]
        if not (conv.get("supports_runtime_model_switch") and buttons):
            await self.tg.send(thread_id, NOT_SWITCHABLE.format(what=what))
            return
        await self.tg.send(thread_id, f"{what} сейчас: {current}", buttons=buttons)

    async def _workdir(self, thread_id, topic, path):
        if topic and topic.conversation_id:
            await self.tg.send(thread_id, "Сессия уже запущена — папку сменить нельзя.")
            return
        if not path:
            await self.tg.send(thread_id, "Укажите путь: /workdir <путь>")
            return
        resolved = self._resolve(path)
        if not resolved:
            await self.tg.send(thread_id, f"Папка не найдена: {os.path.join(self.default_workdir, path)}")
            return
        path = resolved
        if topic:
            self.store.set_workdir(thread_id, path)
        else:
            self.store.add_pending(thread_id, None, path)
        await self.tg.send(thread_id, f"📁 Папка: {path}")

    async def _sessions(self):
        bound = {t.conversation_id for t in self.store.bound()}
        free = [
            c
            for c in await self.agent.list_conversations()
            if c["id"] not in bound and (c.get("tags") or {}).get("archived") != "true"
        ]
        if not free:
            await self.tg.send(None, "Все сессии уже в темах.")
            return
        lines = [
            f"{STATUS_ICONS.get(c['execution_status'], '•')} {self._title(c)} · {c['execution_status']}"
            for c in free
        ]
        buttons = [(self._title(c), f"open:{c['id']}") for c in free]
        await self.tg.send(None, "Сессии без темы:\n" + "\n".join(lines), buttons=buttons)

    @staticmethod
    def _title(conv):
        return (conv.get("title") or conv["id"][:8])[:128]

    async def open_topic(self, cid):
        existing = self.store.by_conversation(cid)
        if existing:
            await self.tg.send(existing.thread_id, "📌 Сессия здесь")
            return
        conv = await self.agent.get_conversation(cid)
        title = self._title(conv)
        thread_id = await self.tg.create_topic(title)
        self.store.bind(thread_id, cid, last_ts=await self.agent.last_event_ts(cid), title=title)
        await self.tg.send(thread_id, f"📌 Подключена сессия {cid} ({conv['execution_status']})")

    async def _diff(self, thread_id, cid):
        conv = await self.agent.get_conversation(cid)
        root = conv["workspace"]["working_dir"]
        changes = await self.agent.git_changes(root)
        if not changes:
            await self.tg.send(thread_id, "Изменений нет.")
            return
        parts = []
        for change in changes:
            diff = await self.agent.git_diff(os.path.join(root, change["path"]))
            parts.append(render_diff(change["path"], diff["original"], diff["modified"]))
        text = "".join(parts)
        if len(text) > TELEGRAM_LIMIT:
            await self.tg.send_file(thread_id, "changes.diff", text.encode())
        else:
            await self.tg.send(thread_id, text)

    async def poll_once(self):
        for topic in self.store.bound():
            try:
                try:
                    await self._poll_topic(topic)
                except ConversationNotFound:
                    await self._session_deleted(topic.thread_id)
            except TopicNotFound:
                self.store.forget(topic.thread_id)
            except Exception:
                log.exception("Polling %s failed", topic.conversation_id)

    async def _session_deleted(self, thread_id):
        """The session was deleted or archived in OpenHands: its topic goes too."""
        self.store.forget(thread_id)
        await self.tg.delete_topic(thread_id)

    async def _poll_topic(self, topic):
        events = await self.agent.events_since(topic.conversation_id, topic.last_ts)
        conv = await self.agent.get_conversation(topic.conversation_id)
        if (conv.get("tags") or {}).get("archived") == "true":
            await self._session_deleted(topic.thread_id)
            return
        await self._forward(topic, events)
        if conv.get("execution_status") == "running":
            await self.tg.typing(topic.thread_id)

    async def _forward(self, topic, events):
        for event in events:
            ts = event.get("timestamp")
            if topic.last_ts and ts and ts <= topic.last_ts:
                continue
            if event.get("kind") == "ACPElicitationRequestEvent":
                await self._ask(topic, event)
            elif event.get("kind") == "ACPElicitationResponseEvent":
                await self._question_ended(event)
            text = self._canvas_message(topic, event) or render_event(event)
            if text:
                for chunk in split_text(text):
                    await self.tg.send(topic.thread_id, chunk)
            if ts:
                topic.last_ts = ts
                self.store.set_last_ts(topic.thread_id, ts)

    def _canvas_message(self, topic, event):
        text = user_text(event)
        if not text:
            return None
        sent = self.sent_texts.get(topic.conversation_id, [])
        if text in sent:
            sent.remove(text)
            return None
        return f"👤 Canvas: {text}"

    # An agent's form question: one message per question, answered by buttons
    # or by replying with text; sent to the agent once every question has an answer.

    async def _ask(self, topic, event):
        groups = parse_groups(event.get("requested_schema") or {})
        if not groups or self.store.question_by_request(event["id"]):
            return
        qid = self.store.add_question(topic.thread_id, topic.conversation_id, event["id"], event["message"], groups)
        for index in range(len(groups)):
            message_id = await self.tg.send(
                topic.thread_id,
                render_group(event["message"], groups, index),
                buttons=group_buttons(qid, groups, index, {}, last=index == len(groups) - 1),
            )
            self.store.set_question_message(qid, index, message_id)

    async def _question_button(self, thread_id, kind, value):
        qid, *rest = (int(part) for part in value.split(":"))
        question = self.store.get_question(qid)
        if not question or question.status != "open":
            await self.tg.send(thread_id, QUESTION_CLOSED)
            return
        if kind == "qs":
            await self._respond(question, "decline")
            return
        index = rest[0]
        group = question.groups[index]
        answers, done = question.answers, question.done
        if kind == "q":
            option = group["options"][rest[1]]["value"]
            if group["kind"] == "multi":
                picked = answers.get(group["field"]) or []
                answers[group["field"]] = (
                    [v for v in picked if v != option] if option in picked else [*picked, option]
                )
                self.store.update_question(qid, answers=answers)
                await self.tg.edit(
                    question.messages[index],
                    render_group(question.message, question.groups, index),
                    buttons=group_buttons(qid, question.groups, index, answers, last=index == len(question.groups) - 1),
                )
                return
            answers[group["field"]] = option
        await self._group_answered(question, index, answers, done, "✅ Выбрано")

    async def _answer_by_reply(self, thread_id, message_id, text):
        found = self.store.question_by_message(thread_id, message_id)
        if not found:
            return False
        qid, index = found
        question = self.store.get_question(qid)
        answers = question.answers
        answers[question.groups[index]["text_field"]] = text
        await self._group_answered(question, index, answers, question.done, "✅ Ответ")
        return True

    async def _group_answered(self, question, index, answers, done, label):
        group = question.groups[index]
        done = sorted({*done, index})
        self.store.update_question(question.id, answers=answers, done=done)
        await self.tg.edit(
            question.messages[index],
            f"{render_group(question.message, question.groups, index)}\n\n{label}: {answer_text(group, answers)}",
        )
        if len(done) == len(question.groups):
            await self._respond(question, "accept", build_content(answers))

    async def _respond(self, question, action, content=None):
        try:
            await self.agent.respond_elicitation(question.conversation_id, question.request_id, action, content)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 400:
                raise
            self.store.update_question(question.id, status="closed")
            await self.tg.send(question.thread_id, QUESTION_CLOSED)
            return
        self.store.update_question(question.id, status="answered")
        if action == "decline":
            await self._show_ending(question, "decline")

    async def _question_ended(self, event):
        question = self.store.question_by_request(event["request_id"])
        if not question or question.status not in ("open", "answered"):
            return
        self.store.update_question(question.id, status=event["action"])
        if event["action"] == "accept":
            answers = event.get("content") or {}
            for index, group in enumerate(question.groups):
                await self.tg.edit(
                    question.messages[index],
                    f"{render_group(question.message, question.groups, index)}\n\n✅ Ответ: {answer_text(group, answers)}",
                )
        else:
            await self._show_ending(question, event["action"])

    async def _show_ending(self, question, action):
        for index in range(len(question.groups)):
            await self.tg.edit(
                question.messages[index],
                f"{render_group(question.message, question.groups, index)}\n\n{QUESTION_ENDINGS[action]}",
            )
