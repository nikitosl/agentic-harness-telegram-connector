import asyncio

import pytest
from telegram.error import BadRequest, TimedOut

from agentic_harness_telegram_connector import bot
from agentic_harness_telegram_connector.config import Config
from agentic_harness_telegram_connector.watchdog import Liveness


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


async def test_failed_get_updates_does_not_count_as_progress(monkeypatch):
    # A leaked connection made every getUpdates fail at once with "Pool timeout";
    # counting those failures as progress kept the watchdog from restarting the bot.
    clock = FakeClock()
    liveness = Liveness(clock)
    request = bot.TrackedRequest(liveness)

    async def pool_timeout(self, *args, **kwargs):
        raise TimedOut("Pool timeout: All connections in the connection pool are occupied.")

    monkeypatch.setattr(bot.HTTPXRequest, "do_request", pool_timeout)
    clock.now = 100
    with pytest.raises(TimedOut):
        await request.do_request("https://api.telegram.org/getUpdates", "POST")
    assert liveness.stale(90)

    async def ok(self, *args, **kwargs):
        return 200, b'{"ok": true, "result": []}'

    monkeypatch.setattr(bot.HTTPXRequest, "do_request", ok)
    await request.do_request("https://api.telegram.org/getUpdates", "POST")
    assert not liveness.stale(90)


@pytest.mark.parametrize("error", ["Message thread not found", "TOPIC_ID_INVALID"])
async def test_deleting_an_already_deleted_topic_is_not_an_error(error):
    class FakeBot:
        async def delete_forum_topic(self, chat_id, thread_id):
            raise BadRequest(error)

    await bot.TelegramAdapter(FakeBot(), -100).delete_topic(7)


def make_config(tmp_path):
    return Config(
        bot_token="123:abc", chat_id=-1001234567890, allowed_user_ids=frozenset({1}),
        agent_server_url="http://agent", session_api_key="k", default_workdir=str(tmp_path),
        db_path=str(tmp_path / "bot.sqlite3"), poll_interval=3, chrome_path="chrome",
    )


def test_command_menu_has_context_and_transfer_but_no_diff():
    names = [c.command for c in bot.COMMANDS]

    assert "diff" not in names
    assert "context" in names and "transfer" in names


async def test_shutdown_before_startup_does_not_crash(tmp_path):
    app = bot.build_app(make_config(tmp_path))

    await app.post_shutdown(app)


class RecordingBot:
    def __init__(self, photo_error=None):
        self.calls = []
        self.photo_error = photo_error
        self.entity_error = None

    async def send_message(self, chat_id, text, **kwargs):
        if self.entity_error and kwargs.get("entities"):
            raise BadRequest(self.entity_error)
        self.calls.append(("send", text, kwargs))

        class Sent:
            message_id = 5

        return Sent()

    async def edit_message_text(self, text, **kwargs):
        if self.entity_error and kwargs.get("entities"):
            raise BadRequest(self.entity_error)
        self.calls.append(("edit", text, kwargs))

    async def send_photo(self, chat_id, photo, **kwargs):
        if self.photo_error:
            raise BadRequest(self.photo_error)
        self.calls.append(("photo", photo, kwargs))

    async def send_document(self, chat_id, document, **kwargs):
        self.calls.append(("document", document, kwargs))

    async def pin_chat_message(self, chat_id, message_id, **kwargs):
        self.calls.append(("pin", message_id, kwargs))


async def test_entities_are_sent_with_the_text():
    recorder = RecordingBot()
    await bot.TelegramAdapter(recorder, -100).send(7, "Готово", entities=[{"type": "bold", "offset": 0, "length": 6}])

    entity = recorder.calls[0][2]["entities"][0]
    assert (entity.type, entity.offset, entity.length) == ("bold", 0, 6)


async def test_text_telegram_cannot_format_is_sent_plain():
    # A rejected entity must not block the topic: the same event would be retried forever.
    recorder = RecordingBot()
    recorder.entity_error = "Entity url '/a.py' is invalid: url host is empty"
    adapter = bot.TelegramAdapter(recorder, -100)
    bold = [{"type": "bold", "offset": 0, "length": 6}]

    assert await adapter.send(7, "Готово", entities=bold) == 5
    await adapter.edit(5, "Готово", entities=bold)

    assert [(kind, text, kwargs["entities"]) for kind, text, kwargs in recorder.calls] == [
        ("send", "Готово", None), ("edit", "Готово", None),
    ]


def test_copy_buttons_put_text_into_the_clipboard():
    markup = bot.TelegramAdapter._markup([("✏️ Сделай так:", "copy:Сделай так: "), ("Да", "rs:0")])

    copy, reply = (row[0] for row in markup.inline_keyboard)
    assert copy.copy_text.text == "Сделай так: " and copy.callback_data is None
    assert reply.callback_data == "rs:0"


async def test_photo_telegram_refuses_is_sent_as_a_file():
    recorder = RecordingBot(photo_error="PHOTO_INVALID_DIMENSIONS")
    await bot.TelegramAdapter(recorder, -100).send_photo(7, b"png")

    assert recorder.calls[0][0] == "document"
    assert recorder.calls[0][2]["filename"] == "image.png"


async def test_summary_pin_is_silent():
    recorder = RecordingBot()
    await bot.TelegramAdapter(recorder, -100).pin(5)

    assert recorder.calls == [("pin", 5, {"disable_notification": True})]


def test_topic_link_points_into_the_forum():
    adapter = bot.TelegramAdapter(RecordingBot(), -1001234567890)

    assert adapter.topic_link(7) == "https://t.me/c/1234567890/7"


async def test_photo_to_a_deleted_topic_reports_the_topic_gone():
    from agentic_harness_telegram_connector.bridge import TopicNotFound

    recorder = RecordingBot(photo_error="Message thread not found")
    with pytest.raises(TopicNotFound):
        await bot.TelegramAdapter(recorder, -100).send_photo(7, b"png")
    assert recorder.calls == []


def test_voice_does_not_hold_up_other_messages_while_it_is_recognised(tmp_path):
    app = bot.build_app(make_config(tmp_path))

    voice = next(h for h in app.handlers[0] if getattr(h, "filters", None) and "VOICE" in str(h.filters))
    assert voice.block is False


class Media:
    def __init__(self, file_name=None):
        self.file_name = file_name


class Message:
    def __init__(self, voice=None, video_note=None, audio=None):
        self.voice, self.video_note, self.audio = voice, video_note, audio


@pytest.mark.parametrize(
    "message, file_path, expected",
    [
        (Message(voice=Media()), "voice/file_1.oga", "voice.ogg"),
        (Message(video_note=Media()), "video_notes/file_2.mp4", "video-note.mp4"),
        (Message(audio=Media("talk.m4a")), "music/file_3.m4a", "talk.m4a"),
        (Message(audio=Media()), "music/file_4.ogg", "file_4.ogg"),
    ],
)
def test_voice_filename_keeps_the_real_extension(message, file_path, expected):
    assert bot.voice_filename(message, file_path) == expected


async def test_voices_in_a_topic_reach_the_agent_in_the_order_sent(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from telegram.ext import ExtBot

    from test_bridge import FakeAgent, FakeTelegram

    async def no_reaction(self, *args, **kwargs):
        pass

    monkeypatch.setattr(ExtBot, "set_message_reaction", no_reaction)
    app = bot.build_app(make_config(tmp_path))
    bridge = app.bot_data["bridge"]
    bridge.agent, bridge.tg = FakeAgent(), FakeTelegram()
    bridge.store.bind(7, "conv-1")

    async def transcribe(data, filename):
        # The first, longer message takes longer to recognise.
        await asyncio.sleep(0.05 if data == b"first" else 0)
        return data.decode()

    bridge.transcribe = transcribe

    def voice_update(data, message_id):
        async def download_as_bytearray():
            return bytearray(data)

        async def get_file():
            return SimpleNamespace(file_path="voice/file.oga", download_as_bytearray=download_as_bytearray)

        message = SimpleNamespace(
            message_id=message_id, message_thread_id=7, is_topic_message=True, reply_to_message=None,
            text=None, effective_attachment=object(), voice=SimpleNamespace(get_file=get_file),
            video_note=None, audio=None,
        )
        return SimpleNamespace(
            effective_chat=SimpleNamespace(id=-1001234567890), effective_user=SimpleNamespace(id=1),
            effective_message=message, message=message,
        )

    voice = next(h for h in app.handlers[0] if "VOICE" in str(getattr(h, "filters", "")))
    await asyncio.gather(voice.callback(voice_update(b"first", 1), None), voice.callback(voice_update(b"second", 2), None))

    assert bridge.agent.calls == [("send", "conv-1", "first"), ("send", "conv-1", "second")]
