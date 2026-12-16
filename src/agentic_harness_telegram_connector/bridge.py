import asyncio
import base64
import logging
import os
import re
import time
from datetime import datetime

import httpx

from .agent_client import ConversationNotFound
from .events import agent_text, context_text, find_mockups, format_markdown, render_event, tool_images, user_text
from .progress import Progress, plural
from .speech import SpeechUnavailable
from .questions import answer_text, build_content, group_buttons, parse_groups, render_group
from .transfer import handoff_request_prompt, transfer_message

log = logging.getLogger(__name__)

GENERAL_HINT = "Создайте тему, чтобы начать новую сессию. /sessions — подключить существующую."
TOPIC_PROMPT = (
    "Новая сессия. Опишите задачу.\n"
    "Папка: {workdir} (/workdir <путь> — сменить)\n"
    "Агент: {agent} (/agent — выбрать)\n"
    "/check_start_settings — проверить, /start — запустить"
)
NOT_BOUND = "В этой теме ещё нет сессии — опишите задачу и запустите её: /start."
START_NEEDS_TASK = "Сначала опишите задачу."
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
VOICE_EMPTY = "🎤 Не расслышал — повторите или напишите текстом."
VOICE_DOWN = "🎤 Сервер распознавания речи недоступен — напишите текстом."
# The recognised text shown back stays well inside Telegram's 4096-character message; the agent gets all of it.
VOICE_PREVIEW_LIMIT = 3000
SUGGESTIONS_STALE = "Варианты ответа устарели — напишите ответ текстом."
SERVER_DOWN = "🔴 Agent Server недоступен — сообщения в сессии пока не доходят. Напишу, когда он вернётся."
SERVER_UP = "🟢 Agent Server снова доступен."
SEND_FAILED_DOWN = "⚠️ Не отправлено: Agent Server недоступен. Повторите, когда он вернётся."
SUMMARY_STATUS = {
    "running": ("🟢", "работает"),
    "finished": ("🟡", "ждёт вас"),
    "idle": ("🟡", "ждёт вас"),
    "waiting_for_confirmation": ("🙋", "ждёт подтверждения"),
    "paused": ("⏸", "на паузе"),
    "error": ("❌", "ошибка"),
    "stuck": ("⚠️", "застрял"),
}
SUMMARY_KEY = "summary_message_id"
# Telegram allows about 20 messages a minute in a group, edits included.
PROGRESS_EDIT_INTERVAL = 10
# The old agent gets this long to refresh its handoff before a transfer goes on without it (as in the UI).
HANDOFF_WAIT_SECONDS = 180
HANDOFF_POLL_SECONDS = 2
BUSY_STATUSES = {"running", "waiting_for_confirmation"}
COPY_TEXT_LIMIT = 256
# Claude's usage endpoint refuses after a few quick calls, so limits are re-read at most this often.
LIMITS_MAX_AGE = 300
# Failures that pass by themselves: the last known numbers stay meaningful.
TRANSIENT_LIMIT_ERRORS = {"rate_limited", "network", "http_error"}
# Which sign-in's limits apply to a session, by its agent server.
LIMIT_PROVIDERS = {"claude-code": "claude", "codex": "codex", "opencode": "opencode"}


class TopicNotFound(Exception):
    """The forum topic was deleted in Telegram."""


def error_text(exc):
    """What the user sees when handling their message failed."""
    if isinstance(exc, httpx.TransportError):
        return SEND_FAILED_DOWN
    if isinstance(exc, httpx.HTTPStatusError):
        return f"⚠️ Agent Server ответил ошибкой {exc.response.status_code}."
    return f"⚠️ {type(exc).__name__}: {exc}"


def _markdown_escape(text):
    return re.sub(r"([\\`*_\[\]()])", r"\\\1", text)


def _safe_name(name):
    return re.sub(r"[\s/\\]+", "_", name.strip()) or "file"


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

    def __init__(
        self, agent, store, tg, default_workdir, parse=None, render=None, clock=time.monotonic, sleep=asyncio.sleep,
        load_limits=None, transcribe=None,
    ):
        self.agent = agent
        self.store = store
        self.tg = tg
        self.default_workdir = default_workdir
        self.parse = parse
        self.render = render
        self.clock = clock
        self.sleep = sleep
        self.load_limits = load_limits
        self.transcribe = transcribe
        self.limits = {}
        self.limits_at = None
        # Per topic, kept in memory: the progress message of the current stretch of steps, the agent's
        # plan, its last message, and the reply buttons on show (message id and the replies' texts).
        self.progress = {}
        self.plans = {}
        self.last_agent_message = {}
        self.suggestions = {}
        self.mockups_sent = set()
        self.server_up = None
        self.conversations = None
        self.summary = None
        self.background = set()
        # One incoming message is handled at a time; recognising a voice message runs beside them,
        # and the voice messages of a topic wait for each other so they reach the agent in order.
        self.handling = asyncio.Lock()
        self.voice_turns = {}
        self.transferring = set()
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

    async def _send_to_session(self, thread_id, text, images=None):
        """Send text to the topic's session; False when the topic has none (any more)."""
        topic = self.store.get(thread_id)
        if not (topic and topic.conversation_id):
            return False
        # Known as the bot's own before the request: a poll during it must not show the echo as Canvas's.
        sent = self.sent_texts.setdefault(topic.conversation_id, [])
        if text.strip():
            sent.append(text.strip())
        try:
            await self.agent.send_message(topic.conversation_id, text, images)
        except Exception as exc:
            if text.strip():
                sent.remove(text.strip())
            if not isinstance(exc, ConversationNotFound):
                raise
            await self._session_deleted(thread_id, topic.conversation_id)
            return True
        await self._clear_suggestions(thread_id)
        self.last_agent_message.pop(thread_id, None)
        return True

    # Attachments: a photo goes to the agent as an image; a file is saved in the session's folder
    # and the agent gets its path. Before the session starts, both are saved and added to the task.

    async def photo(self, thread_id, data, caption):
        if thread_id is None:
            await self.tg.send(None, GENERAL_HINT)
            return
        url = "data:image/jpeg;base64," + base64.b64encode(data).decode()
        if not await self._send_to_session(thread_id, caption or "", [url]):
            await self._attach_to_task(thread_id, f"photo-{datetime.now():%Y%m%d-%H%M%S}.jpg", data)

    async def file(self, thread_id, filename, data, caption):
        if thread_id is None:
            await self.tg.send(None, GENERAL_HINT)
            return
        topic = self.store.get(thread_id)
        if not (topic and topic.conversation_id):
            await self._attach_to_task(thread_id, filename, data)
            return
        conv = await self.agent.get_conversation(topic.conversation_id)
        path = os.path.join(conv["workspace"]["working_dir"], _safe_name(filename))
        await self.agent.upload(path, data)
        await self._send_to_session(thread_id, f"{caption}\n\nФайлы: {path}" if caption else f"Файлы: {path}")

    async def _attach_to_task(self, thread_id, filename, data):
        topic = self.store.get(thread_id)
        path = os.path.join((topic and topic.workdir) or self.default_workdir, _safe_name(filename))
        await self.agent.upload(path, data)
        self.store.append_task(thread_id, f"Файл: {path}", self.default_workdir)
        await self.tg.send(thread_id, f"📎 Сохранён: {path} — путь добавлен в задачу.")

    def voice_turn(self, thread_id):
        return self.voice_turns.setdefault(thread_id, asyncio.Lock())

    async def voice(self, thread_id, download, filename, reply_to=None):
        """Recognise a voice message, show what was heard and handle it as the same text typed."""
        try:
            text = await self.transcribe(await download(), filename)
        except SpeechUnavailable:
            log.warning("Speech recognition failed", exc_info=True)
            await self.tg.send(thread_id, VOICE_DOWN)
            return
        if not text.strip():
            await self.tg.send(thread_id, VOICE_EMPTY)
            return
        preview = text if len(text) <= VOICE_PREVIEW_LIMIT else text[:VOICE_PREVIEW_LIMIT] + "…"
        async with self.handling:
            await self.tg.send(thread_id, f"🎤 {preview}")
            await self.text(thread_id, text, reply_to=reply_to)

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
        if name == "context":
            conv = await self.agent.get_conversation(cid)
            provider = LIMIT_PROVIDERS.get((conv.get("tags") or {}).get("acpserver"))
            limits = (await self._limits()).get(provider) if provider else None
            await self.tg.send(thread_id, context_text(conv, limits, now=time.time() * 1000))
        elif name == "transfer":
            await self._transfer_picker(thread_id, cid)
        elif name in ("pause", "interrupt", "run"):
            await getattr(self.agent, name)(cid)
            await self.tg.send(thread_id, f"👌 {name}")
        elif name == "model":
            await self._model_picker(thread_id, cid)
        elif name == "effort":
            await self._effort_picker(thread_id, cid)

    async def callback(self, thread_id, data, message_id=None):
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
        if kind == "rs":
            await self._reply_button(thread_id, int(value), message_id)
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
        elif kind == "tr":
            if thread_id in self.transferring:
                await self.tg.send(thread_id, "Передача уже идёт.")
                return
            self.transferring.add(thread_id)
            task = asyncio.create_task(self._transfer(thread_id, topic, value))
            self.background.add(task)
            task.add_done_callback(self.background.discard)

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
        free = self._free(await self.agent.list_conversations())
        if not free:
            await self.tg.send(None, "Незаконченных сессий без темы нет.")
            return
        lines = [
            f"{STATUS_ICONS.get(c.get('execution_status'), '•')} {self._title(c)} · {c.get('execution_status', '?')}"
            for c in free
        ]
        buttons = [(self._title(c), f"open:{c['id']}") for c in free]
        await self.tg.send(None, "Сессии без темы:\n" + "\n".join(lines), buttons=buttons)

    def _free(self, conversations):
        """Sessions /sessions offers to attach: no topic yet, not archived, not finished."""
        bound = {t.conversation_id for t in self.store.bound()}
        return [
            c for c in conversations
            if c["id"] not in bound and not self._archived(c) and c.get("execution_status") != "finished"
        ]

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

    async def poll_once(self):
        try:
            self.conversations = await self.agent.list_conversations()
        except httpx.TransportError:
            await self._server_reachable(False)
            return
        await self._server_reachable(True)
        for topic in self.store.bound():
            try:
                try:
                    await self._poll_topic(topic)
                except ConversationNotFound:
                    await self._session_deleted(topic.thread_id, topic.conversation_id)
            except TopicNotFound:
                self.store.forget(topic.thread_id)
            except httpx.TransportError:
                await self._server_reachable(False)
                return
            except Exception:
                log.exception("Polling %s failed", topic.conversation_id)

    async def _server_reachable(self, up):
        """One message in General and one log line each time the Agent Server goes away or comes back."""
        if up == self.server_up:
            return
        was_down = self.server_up is False
        self.server_up = up
        if not up:
            log.warning("Agent Server is unreachable")
            await self.tg.send(None, SERVER_DOWN)
        elif was_down:
            log.info("Agent Server is reachable again")
            await self.tg.send(None, SERVER_UP)

    async def update_summary(self):
        """Keep the pinned message in General listing every topic's session and its status."""
        if not self.server_up:
            return
        by_id = {c["id"]: c for c in self.conversations}
        lines = []
        for topic in self.store.bound():
            conv = by_id.get(topic.conversation_id)
            if not conv:
                continue
            icon, label = SUMMARY_STATUS.get(conv["execution_status"], ("•", conv["execution_status"]))
            title = _markdown_escape(topic.title or self._title(conv))
            lines.append(f"{icon} [{title}]({self.tg.topic_link(topic.thread_id)}) — {label}")
        free = len(self._free(self.conversations))
        tail = f"\n\n{free} {plural(free, 'сессия', 'сессии', 'сессий')} без темы — /sessions" if free else ""
        shown = len(lines)
        while True:
            more = f"\n… и ещё {len(lines) - shown}" if shown < len(lines) else ""
            markdown = "📌 **Сессии**\n" + ("\n".join(lines[:shown]) or "В темах сессий нет.") + more + tail
            chunks = format_markdown(markdown)
            if len(chunks) == 1 or shown == 0:
                break
            shown -= 1
        if markdown == self.summary:
            return
        text, entities = chunks[0]
        message_id = self.store.get_meta(SUMMARY_KEY)
        if message_id:
            try:
                await self.tg.edit(int(message_id), text, entities=entities)
            except Exception:
                log.warning("Could not edit the session summary, sending a new one", exc_info=True)
                message_id = None
        if not message_id:
            message_id = await self.tg.send(None, text, entities=entities)
            await self.tg.pin(message_id)
            self.store.set_meta(SUMMARY_KEY, str(message_id))
        self.summary = markdown

    @staticmethod
    def _archived(conv):
        return (conv.get("tags") or {}).get("archived") == "true"

    async def _session_deleted(self, thread_id, conversation_id):
        """The session was deleted or archived in the UI: its topic goes too, unless it follows another one by now."""
        topic = self.store.get(thread_id)
        if not topic or topic.conversation_id != conversation_id:
            return
        self.store.forget(thread_id)
        await self.tg.delete_topic(thread_id)

    async def _poll_topic(self, topic):
        events = await self.agent.events_since(topic.conversation_id, topic.last_ts)
        conv = await self.agent.get_conversation(topic.conversation_id)
        if self._archived(conv):
            await self._session_deleted(topic.thread_id, topic.conversation_id)
            return
        await self._forward(topic, events, conv)
        if conv.get("execution_status") == "running":
            await self.tg.typing(topic.thread_id)

    async def _forward(self, topic, events, conv):
        thread_id = topic.thread_id
        for event in events:
            ts = event.get("timestamp")
            if topic.last_ts and ts and ts <= topic.last_ts:
                continue
            kind, key = event.get("kind"), event.get("key")
            if kind == "ACPElicitationRequestEvent":
                await self._ask(topic, event)
            elif kind == "ACPElicitationResponseEvent":
                await self._question_ended(event)
            elif kind == "ACPToolCallEvent":
                self._step(thread_id, event)
                for image in tool_images(event):
                    await self.tg.send_photo(thread_id, image)
            elif kind == "ACPPlanEvent":
                self.plans[thread_id] = event.get("entries") or []
                if thread_id in self.progress:
                    self.progress[thread_id].dirty = True
            elif kind == "ConversationStateUpdateEvent" and key == "reply_suggestions":
                await self._suggest(thread_id, event.get("value") or [])
            elif kind == "ConversationStateUpdateEvent" and key == "execution_status" and event["value"] != "running":
                await self._close_progress(thread_id, ts, turn_over=True)
            text = await self._canvas_message(topic, event) or render_event(event)
            if text:
                await self._close_progress(thread_id, ts)
                message_id = await self._send_markdown(thread_id, text)
                if event.get("source") == "agent" and kind in ("MessageEvent", "ActionEvent"):
                    self.last_agent_message[thread_id] = message_id
                    await self._send_mockups(thread_id, conv, text)
            if ts:
                topic.last_ts = ts
                self.store.set_last_ts(thread_id, ts)
        await self._flush_progress(thread_id)

    async def _send_markdown(self, thread_id, markdown):
        message_id = None
        for text, entities in format_markdown(markdown):
            message_id = await self.tg.send(thread_id, text, entities=entities or None)
        return message_id

    async def _canvas_message(self, topic, event):
        text = user_text(event)
        if not text:
            return None
        sent = self.sent_texts.get(topic.conversation_id, [])
        if text in sent:
            sent.remove(text)
            return None
        await self._clear_suggestions(topic.thread_id)
        return f"👤 Canvas: {text}"

    # Live progress: steps between two messages share one message. It is sent at the end of a poll
    # and then edited at most every PROGRESS_EDIT_INTERVAL seconds; it gets its final form when the
    # agent speaks or the turn ends.

    def _step(self, thread_id, event):
        progress = self.progress.get(thread_id)
        if progress is None:
            progress = self.progress[thread_id] = Progress(started=event.get("timestamp"))
        progress.add(event)

    async def _flush_progress(self, thread_id):
        progress = self.progress.get(thread_id)
        if not (progress and progress.dirty):
            return
        text, entities = progress.render(self.plans.get(thread_id, []))
        if progress.message_id is None:
            progress.message_id = await self.tg.send(thread_id, text, entities=entities)
        elif self.clock() - progress.edited_at >= PROGRESS_EDIT_INTERVAL:
            await self.tg.edit(progress.message_id, text, entities=entities)
        else:
            return
        progress.edited_at = self.clock()
        progress.dirty = False

    async def _close_progress(self, thread_id, ended, turn_over=False):
        progress = self.progress.pop(thread_id, None)
        if not progress:
            return
        text, entities = progress.render(self.plans.get(thread_id, []), ended=ended, turn_over=turn_over)
        if progress.message_id is None:
            await self.tg.send(thread_id, text, entities=entities)
        else:
            await self.tg.edit(progress.message_id, text, entities=entities)

    async def _send_mockups(self, thread_id, conv, text):
        """A mockup the agent names comes as a picture and as the HTML file itself."""
        workdir = (conv.get("workspace") or {}).get("working_dir")
        if not workdir:
            return
        root = os.path.realpath(workdir)
        for path in find_mockups(text):
            path = os.path.realpath(os.path.join(root, path))
            # Only files of this session's workspace: a path may point anywhere, symlinks included.
            if os.path.commonpath([root, path]) != root or not os.path.isfile(path):
                continue
            key = (path, os.path.getmtime(path))
            if key in self.mockups_sent:
                continue
            self.mockups_sent.add(key)
            png = await self.render(path) if self.render else None
            if png:
                await self.tg.send_photo(thread_id, png)
            with open(path, "rb") as file:
                await self.tg.send_file(thread_id, os.path.basename(path), file.read())

    # Reply suggestions: the replies the UI offers as chips become buttons under the agent's last message.

    async def _suggest(self, thread_id, suggestions):
        await self._clear_suggestions(thread_id)
        if not suggestions:
            return
        buttons = [
            (s["text"].strip(), f"rs:{index}") if s.get("send") else
            (f"✏️ {s['text'].strip()}", f"copy:{s['text'][:COPY_TEXT_LIMIT]}")
            for index, s in enumerate(suggestions)
        ]
        message_id = self.last_agent_message.get(thread_id)
        if message_id:
            await self.tg.set_buttons(message_id, buttons)
        else:
            message_id = await self.tg.send(thread_id, "Варианты ответа:", buttons=buttons)
        self.suggestions[thread_id] = (message_id, [s["text"] for s in suggestions])

    async def _clear_suggestions(self, thread_id):
        shown = self.suggestions.pop(thread_id, None)
        if shown:
            await self.tg.set_buttons(shown[0], None)

    async def _reply_button(self, thread_id, index, message_id=None):
        shown = self.suggestions.get(thread_id)
        if not shown or index >= len(shown[1]) or (message_id and message_id != shown[0]):
            # Buttons left from before a restart or an older turn: take them away too.
            if message_id:
                await self.tg.set_buttons(message_id, None)
            await self.tg.send(thread_id, SUGGESTIONS_STALE)
            return
        text = shown[1][index]
        if await self._send_to_session(thread_id, text):
            await self.tg.send(thread_id, f"↩️ {text}")

    # Moving the task to another agent, as the UI does: the old agent refreshes its handoff, a new
    # session starts with the handoff, a summary and every user message, the old one is paused, and
    # the topic follows the new session.

    async def _limits(self):
        """Limits by provider, re-read when older than LIMITS_MAX_AGE; a transient failure keeps the last numbers."""
        if self.load_limits is not None and (self.limits_at is None or self.clock() - self.limits_at >= LIMITS_MAX_AGE):
            self.limits_at = self.clock()
            for provider in await self.load_limits():
                known = self.limits.get(provider["id"])
                if provider.get("error") in TRANSIENT_LIMIT_ERRORS and known and known.get("windows"):
                    continue
                self.limits[provider["id"]] = provider
        return self.limits

    async def _transfer_picker(self, thread_id, cid):
        conv = await self.agent.get_conversation(cid)
        profiles = await self.agent.list_profiles()
        current = self._session_profile(conv, self.store.get(thread_id))
        buttons = [(p["name"], f"tr:{p['id']}") for p in profiles["profiles"] if p["id"] != current]
        if not buttons:
            await self.tg.send(thread_id, "Других агентов нет.")
            return
        name = self._profile_name(profiles, current) if current else "неизвестно"
        await self.tg.send(thread_id, f"Кому передать задачу? Сейчас: {name}", buttons=buttons)

    @staticmethod
    def _session_profile(conv, topic):
        launched = (conv.get("launched_agent_profile") or {}).get("agent_profile_id")
        return launched or (topic and topic.profile_id)

    async def _transfer(self, thread_id, topic, profile_id):
        try:
            await self._move_to_agent(thread_id, topic, profile_id)
        except Exception as exc:
            log.exception("Transfer of %s failed", topic.conversation_id)
            await self.tg.send(thread_id, error_text(exc))
        finally:
            self.transferring.discard(thread_id)

    async def _move_to_agent(self, thread_id, topic, profile_id):
        cid = topic.conversation_id
        conv = await self.agent.get_conversation(cid)
        profiles = await self.agent.list_profiles()
        from_id = self._session_profile(conv, topic)
        from_agent = self._profile_name(profiles, from_id) if from_id else "agent"
        to_agent = self._profile_name(profiles, profile_id)
        if profile_id == from_id:
            await self.tg.send(thread_id, f"Сессия уже у агента {to_agent}.")
            return
        await self.tg.send(thread_id, f"🔁 Передаю {to_agent}: прошу текущего агента обновить handoff (до 3 мин)…")
        user_messages = await self.agent.user_messages(cid)
        sent_at = datetime.now().isoformat()
        prompt = handoff_request_prompt(to_agent)
        await self.agent.send_message(cid, prompt)
        self.sent_texts.setdefault(cid, []).append(prompt.strip())
        reply = await self._wait_for_handoff(cid, sent_at)
        # Read after the wait so the summary covers the handoff reply.
        summary = await self.agent.agent_handoff(cid)
        title = topic.title or conv.get("title") or cid
        text, images = transfer_message(title, from_agent, to_agent, reply, user_messages, summary)
        # The new session starts empty and gets its message once the old one is paused, so the two
        # agents never work in the folder at once.
        new = await self.agent.create_conversation(None, conv["workspace"]["working_dir"], profile_id)
        # The old agent has normally answered and gone idle; a failed stop must not strand the new session.
        try:
            await self.agent.pause(cid)
        except Exception:
            log.warning("Could not pause %s after the transfer", cid, exc_info=True)
        self.sent_texts.setdefault(new["id"], []).append(text.strip())
        await self.agent.send_message(new["id"], text, images or None)
        if topic.title or conv.get("title"):
            await self.agent.set_title(new["id"], title)
        self.store.bind(thread_id, new["id"])
        for state in (self.progress, self.last_agent_message, self.suggestions):
            state.pop(thread_id, None)
        await self.tg.send(
            thread_id,
            f"🚀 Задача передана {to_agent}: новая сессия {new['id']}. "
            "Старая остановлена, тема теперь ведёт новую сессию.",
        )

    async def _wait_for_handoff(self, cid, sent_at):
        """The old agent's reply once it has stopped working, or None when it does not answer in time."""
        for _ in range(HANDOFF_WAIT_SECONDS // HANDOFF_POLL_SECONDS):
            await self.sleep(HANDOFF_POLL_SECONDS)
            try:
                events = await self.agent.events_since(cid, sent_at)
                conv = await self.agent.get_conversation(cid)
            except Exception:
                log.warning("Waiting for the handoff of %s failed, retrying", cid, exc_info=True)
                continue
            replies = [text for text in map(agent_text, events) if text]
            if replies and conv.get("execution_status") not in BUSY_STATUSES:
                return replies[-1]
        return None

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
