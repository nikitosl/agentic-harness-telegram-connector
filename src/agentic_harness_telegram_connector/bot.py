import asyncio
import logging
import os

import httpx
from telegram import BotCommand, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters
from telegram.request import HTTPXRequest

from .agent_client import AgentClient
from .bridge import Bridge, TopicNotFound, error_text, with_receipt
from .config import Config
from . import settings_parser
from .limits import load_limits
from .render import render_html
from .speech import transcribe
from .store import Store
from .watchdog import Liveness, watch

log = logging.getLogger(__name__)

# A long poll lasts up to 10 s and PTB backs off for at most 30 s between failed
# attempts, so 90 s without a successful getUpdates call means polling is stuck
# (or the network is down, and a fresh process costs nothing).
POLLING_STALE_AFTER = 90
WATCHDOG_INTERVAL = 15

COMMANDS = [
    BotCommand("sessions", "Сессии без темы (в General)"),
    BotCommand("start", "Запустить сессию с заданными настройками"),
    BotCommand("check_start_settings", "Как будет запущена сессия"),
    BotCommand("clear_task", "Очистить текст задачи"),
    BotCommand("workdir", "Папка новой сессии: /workdir <путь>"),
    BotCommand("agent", "Агент (harness) новой сессии"),
    BotCommand("model", "Сменить модель сессии"),
    BotCommand("effort", "Сменить уровень рассуждений"),
    BotCommand("pause", "Пауза"),
    BotCommand("interrupt", "Прервать текущий шаг"),
    BotCommand("run", "Продолжить"),
    BotCommand("context", "Модель, контекст и лимиты агента"),
    BotCommand("transfer", "Передать задачу другому агенту"),
]


class TrackedRequest(HTTPXRequest):
    """getUpdates transport that records each successful call."""

    def __init__(self, liveness, **kwargs):
        super().__init__(**kwargs)
        self.liveness = liveness

    async def do_request(self, *args, **kwargs):
        # Failures do not count: a leaked proxy connection once made every call fail
        # instantly with "Pool timeout" for hours while the bot looked alive.
        result = await super().do_request(*args, **kwargs)
        self.liveness.mark()
        return result


def _raise_if_topic_gone(exc, thread_id):
    if "thread not found" in str(exc).lower():
        raise TopicNotFound(thread_id) from exc
    raise exc


class TelegramAdapter:
    def __init__(self, bot, chat_id):
        self.bot = bot
        self.chat_id = chat_id

    @staticmethod
    def _markup(buttons):
        if not buttons:
            return None
        # A (label, data) pair is a row of its own; a list of pairs is one row.
        rows = [item if isinstance(item, list) else [item] for item in buttons]
        return InlineKeyboardMarkup([[TelegramAdapter._button(label, data) for label, data in row] for row in rows])

    @staticmethod
    def _button(label, data):
        # "copy:<text>" puts the text into the clipboard to finish and send by hand.
        if data.startswith("copy:"):
            return InlineKeyboardButton(label, copy_text=CopyTextButton(data.removeprefix("copy:")))
        return InlineKeyboardButton(label, callback_data=data)

    @staticmethod
    def _entities(entities):
        return [MessageEntity(**entity) for entity in entities] if entities else None

    async def send(self, thread_id, text, buttons=None, entities=None):
        try:
            message = await self.bot.send_message(
                self.chat_id, text, message_thread_id=thread_id, reply_markup=self._markup(buttons),
                entities=self._entities(entities),
            )
        except BadRequest as exc:
            if not entities or "thread not found" in str(exc).lower():
                _raise_if_topic_gone(exc, thread_id)
            log.warning("Telegram refused the formatting, sending plain text: %s", exc)
            return await self.send(thread_id, text, buttons)
        return message.message_id

    async def edit(self, message_id, text, buttons=None, entities=None):
        try:
            await self.bot.edit_message_text(
                text, chat_id=self.chat_id, message_id=message_id, reply_markup=self._markup(buttons),
                entities=self._entities(entities),
            )
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return
            if not entities:
                raise
            log.warning("Telegram refused the formatting, editing to plain text: %s", exc)
            await self.edit(message_id, text, buttons)

    async def set_buttons(self, message_id, buttons):
        try:
            await self.bot.edit_message_reply_markup(
                chat_id=self.chat_id, message_id=message_id, reply_markup=self._markup(buttons)
            )
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise

    async def send_photo(self, thread_id, data):
        try:
            await self.bot.send_photo(self.chat_id, data, message_thread_id=thread_id)
            return
        except BadRequest as exc:
            if "thread not found" in str(exc).lower():
                raise TopicNotFound(thread_id) from exc
        # Too large or too long for a photo (a full-page screenshot): a file keeps it whole.
        try:
            await self.bot.send_document(self.chat_id, data, filename="image.png", message_thread_id=thread_id)
        except BadRequest as exc:
            _raise_if_topic_gone(exc, thread_id)

    async def pin(self, message_id):
        await self.bot.pin_chat_message(self.chat_id, message_id, disable_notification=True)

    def topic_link(self, thread_id):
        return f"https://t.me/c/{str(self.chat_id).removeprefix('-100')}/{thread_id}"

    async def delete_topic(self, thread_id):
        try:
            await self.bot.delete_forum_topic(self.chat_id, thread_id)
        except BadRequest as exc:
            # Already deleted in Telegram: nothing left to remove.
            if not any(s in str(exc).lower() for s in ("thread not found", "topic_id_invalid")):
                raise

    async def typing(self, thread_id):
        try:
            await self.bot.send_chat_action(self.chat_id, ChatAction.TYPING, message_thread_id=thread_id)
        except BadRequest as exc:
            _raise_if_topic_gone(exc, thread_id)

    async def send_file(self, thread_id, filename, data):
        await self.bot.send_document(self.chat_id, document=data, filename=filename, message_thread_id=thread_id)

    async def create_topic(self, name):
        topic = await self.bot.create_forum_topic(self.chat_id, name)
        return topic.message_thread_id


def thread_of(message):
    return message.message_thread_id if message.is_topic_message else None


def voice_filename(message, file_path):
    """A name whose extension tells Whisper's ffmpeg the codec."""
    if message.voice:
        return "voice.ogg"
    if message.video_note:
        return "video-note.mp4"
    return message.audio.file_name or os.path.basename(file_path or "") or "audio"


def build_app(cfg):
    liveness = Liveness()
    app = (
        Application.builder()
        .token(cfg.bot_token)
        .get_updates_request(TrackedRequest(liveness, connection_pool_size=1))
        .build()
    )
    http = httpx.AsyncClient(
        base_url=cfg.agent_server_url, headers={"X-Session-API-Key": cfg.session_api_key}, timeout=30
    )
    # A long voice message takes Whisper a while to recognise.
    speech_http = httpx.AsyncClient(timeout=300)
    tg = TelegramAdapter(app.bot, cfg.chat_id)
    async def render(path):
        return await render_html(path, cfg.chrome_path)

    bridge = Bridge(
        AgentClient(http), Store(cfg.db_path), tg, cfg.default_workdir,
        parse=settings_parser.parse, render=render, load_limits=load_limits,
        transcribe=lambda data, filename: transcribe(speech_http, cfg.whisper_url, data, filename),
    )

    app.bot_data["bridge"] = bridge

    def guarded(handler, beside_others=False):
        """Check the sender, mark the message and report failures; handle one message at a time,
        or, `beside_others`, run alongside them in the order of the topic's own such messages."""

        async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
            chat, user = update.effective_chat, update.effective_user
            if not cfg.allows(chat and chat.id, user and user.id):
                log.warning("Ignored update from chat=%s user=%s", chat and chat.id, user and user.id)
                return
            message = update.effective_message
            thread_id = thread_of(message) if message else None

            async def react(emoji):
                await app.bot.set_message_reaction(cfg.chat_id, update.message.message_id, reaction=emoji)

            async def action():
                await handler(update, context, thread_id)

            lock = bridge.voice_turn(thread_id) if beside_others else bridge.handling
            try:
                async with lock:
                    if update.message and (update.message.text or update.message.effective_attachment):
                        await with_receipt(react, action)
                    else:
                        await action()
            except TopicNotFound:
                bridge.store.forget(thread_id)
            except httpx.TransportError as exc:
                log.warning("Agent Server is unreachable: %s", exc)
                await tg.send(thread_id, error_text(exc))
            except Exception as exc:
                log.exception("Handler failed")
                await tg.send(thread_id, error_text(exc))

        return wrapper

    async def on_topic_created(update, context, thread_id):
        await bridge.topic_created(thread_id, update.effective_message.forum_topic_created.name)

    async def on_topic_closed(update, context, thread_id):
        await bridge.topic_closed(thread_id)

    async def on_text(update, context, thread_id):
        message = update.effective_message
        reply = message.reply_to_message
        await bridge.text(thread_id, message.text, reply_to=reply.message_id if reply else None)

    async def on_photo(update, context, thread_id):
        message = update.effective_message
        file = await message.photo[-1].get_file()
        await bridge.photo(thread_id, bytes(await file.download_as_bytearray()), message.caption)

    async def on_document(update, context, thread_id):
        message = update.effective_message
        file = await message.document.get_file()
        data = bytes(await file.download_as_bytearray())
        await bridge.file(thread_id, message.document.file_name or "file", data, message.caption)

    async def on_voice(update, context, thread_id):
        message = update.effective_message
        reply = message.reply_to_message
        file = await (message.voice or message.video_note or message.audio).get_file()

        async def download():
            return bytes(await file.download_as_bytearray())

        await bridge.voice(
            thread_id, download, voice_filename(message, file.file_path), reply_to=reply.message_id if reply else None
        )

    async def on_command(update, context, thread_id):
        name = update.effective_message.text.split()[0][1:].split("@")[0]
        await bridge.command(thread_id, name, " ".join(context.args))

    async def on_button(update, context, thread_id):
        query = update.callback_query
        await query.answer()
        await bridge.callback(thread_id, query.data, message_id=query.message and query.message.message_id)

    async def poll_forever():
        while True:
            try:
                await bridge.poll_once()
                await bridge.update_summary()
            except Exception:
                log.exception("Polling agent-server failed")
            await asyncio.sleep(cfg.poll_interval)

    async def post_init(application):
        await application.bot.set_my_commands(COMMANDS)
        application.bot_data["poller"] = asyncio.create_task(poll_forever())
        application.bot_data["watchdog"] = asyncio.create_task(
            watch(liveness, POLLING_STALE_AFTER, WATCHDOG_INTERVAL)
        )

    async def post_shutdown(application):
        # Missing when startup failed before post_init ran.
        for name in ("poller", "watchdog"):
            if name in application.bot_data:
                application.bot_data[name].cancel()
        await http.aclose()
        await speech_http.aclose()

    app.post_init = post_init
    app.post_shutdown = post_shutdown
    app.add_handler(MessageHandler(filters.StatusUpdate.FORUM_TOPIC_CREATED, guarded(on_topic_created)))
    app.add_handler(MessageHandler(filters.StatusUpdate.FORUM_TOPIC_CLOSED, guarded(on_topic_closed)))
    app.add_handler(CommandHandler([c.command for c in COMMANDS], guarded(on_command)))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, guarded(on_text)))
    app.add_handler(MessageHandler(filters.PHOTO, guarded(on_photo)))
    app.add_handler(MessageHandler(filters.Document.ALL, guarded(on_document)))
    # Recognising a long voice message takes a while; other messages are handled meanwhile.
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO | filters.VIDEO_NOTE, guarded(on_voice, beside_others=True), block=False))
    app.add_handler(
        CallbackQueryHandler(guarded(on_button), pattern=r"^(open|agent|model|effort|do|q|qd|qs|rs|tr):")
    )
    return app


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx and ExtBot log full request URLs, and Telegram URLs contain the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram.ext.ExtBot").setLevel(logging.INFO)
    # PTB reports polling retries (timeouts, proxy errors) only at DEBUG on this logger.
    logging.getLogger("telegram.ext").setLevel(logging.DEBUG)
    build_app(Config.from_env(os.environ)).run_polling(allowed_updates=Update.ALL_TYPES)
