import asyncio

import httpx
import pytest

from agentic_harness_telegram_connector.agent_client import ConversationNotFound
from agentic_harness_telegram_connector.bridge import Bridge, TopicNotFound, error_text, with_receipt
from agentic_harness_telegram_connector.speech import SpeechUnavailable
from agentic_harness_telegram_connector.store import Store


class FakeAgent:
    def __init__(self):
        self.calls = []
        self.conversations = []
        self.events = {}
        self.deleted = set()
        self.closed_questions = set()
        self.down = False
        self.user_events = {}
        self.handoff = None
        self.uploads = []
        self.on_send = None
        self.on_create = None

    async def list_profiles(self):
        return {
            "profiles": [{"id": "profile-1", "name": "claude-code"}, {"id": "profile-2", "name": "codex"}],
            "active_agent_profile_id": "profile-1",
        }

    async def switch_model(self, cid, model):
        self.calls.append(("model", cid, model))

    async def switch_effort(self, cid, effort):
        self.calls.append(("effort", cid, effort))

    async def create_conversation(self, text, workdir, profile_id, images=None):
        self.calls.append(("create", text, workdir, profile_id) + ((images,) if images else ()))
        if self.on_create:
            await self.on_create()
        return {"id": "conv-new"}

    async def set_title(self, cid, title):
        self.calls.append(("title", cid, title))

    async def send_message(self, cid, text, images=None):
        if self.down:
            raise httpx.ConnectError("All connection attempts failed")
        if self.on_send:
            await self.on_send()
        if cid in self.deleted:
            raise ConversationNotFound(cid)
        self.calls.append(("send", cid, text) + ((images,) if images else ()))

    async def pause(self, cid):
        self.calls.append(("pause", cid))

    async def respond_elicitation(self, cid, request_id, action, content=None):
        if request_id in self.closed_questions:
            request = httpx.Request("POST", "http://agent/respond")
            raise httpx.HTTPStatusError("closed", request=request, response=httpx.Response(400, request=request))
        self.calls.append(("respond", cid, request_id, action, content))

    async def interrupt(self, cid):
        self.calls.append(("interrupt", cid))

    async def run(self, cid):
        self.calls.append(("run", cid))

    async def list_conversations(self):
        if self.down:
            raise httpx.ConnectError("All connection attempts failed")
        return self.conversations

    async def get_conversation(self, cid):
        if cid in self.deleted:
            raise ConversationNotFound(cid)
        default = {"id": cid, "execution_status": "idle"}
        return next((c for c in self.conversations if c["id"] == cid), default)

    async def events_since(self, cid, ts):
        if cid in self.deleted:
            raise ConversationNotFound(cid)
        return self.events.get(cid, [])

    async def last_event_ts(self, cid):
        return "2026-12-03T09:00:00"

    async def user_messages(self, cid):
        return self.user_events.get(cid, [])

    async def agent_handoff(self, cid):
        return self.handoff

    async def upload(self, path, data):
        self.uploads.append((path, data))


class FakeTelegram:
    def __init__(self):
        self.sent = []
        self.files = []
        self.next_thread = 100
        self.gone = set()
        self.typed = []
        self.edits = {}
        self.edit_count = 0
        self.entities = {}
        self.deleted_topics = []
        self.photos = []
        self.buttons = {}
        self.pinned = []

    async def send(self, thread_id, text, buttons=None, entities=None):
        if thread_id in self.gone:
            raise TopicNotFound(thread_id)
        self.sent.append((thread_id, text, buttons))
        self.entities[1000 + len(self.sent)] = entities
        return 1000 + len(self.sent)

    async def edit(self, message_id, text, buttons=None, entities=None):
        self.edits[message_id] = (text, buttons)
        self.entities[message_id] = entities
        self.edit_count += 1

    async def set_buttons(self, message_id, buttons):
        self.buttons[message_id] = buttons

    async def send_photo(self, thread_id, data):
        self.photos.append((thread_id, data))

    async def pin(self, message_id):
        self.pinned.append(message_id)

    def topic_link(self, thread_id):
        return f"https://t.me/c/1/{thread_id}"

    async def delete_topic(self, thread_id):
        self.deleted_topics.append(thread_id)

    async def typing(self, thread_id):
        if thread_id in self.gone:
            raise TopicNotFound(thread_id)
        self.typed.append(thread_id)

    async def send_file(self, thread_id, filename, data):
        self.files.append((thread_id, filename, data))

    async def create_topic(self, name):
        self.next_thread += 1
        self.created_topic = name
        return self.next_thread


class FakeParser:
    """By default the whole message is the task, as if it named no folder or agent."""

    def __init__(self):
        self.parsed = None
        self.calls = []

    async def parse(self, text, agent_names):
        self.calls.append((text, agent_names))
        if isinstance(self.parsed, Exception):
            raise self.parsed
        return self.parsed or {"workdir": None, "agent": None, "task": text}


SETTINGS_BUTTONS = [
    [
        ("▶️ Запустить", "do:start"),
        ("🔍 Проверить настройки", "do:check_start_settings"),
        ("🧹 Очистить задачу", "do:clear_task"),
    ]
]


@pytest.fixture
def parser():
    return FakeParser()


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def rendered():
    return []


class LimitLoads(list):
    """Each call of the limits loader; returns `next` (the providers) every time."""

    def __init__(self):
        super().__init__()
        self.next = [
            {"id": "claude", "plan": "team", "error": None,
             "windows": [{"kind": "five_hour", "usedPercent": 18, "resetsAt": 4_000_000_000_000}]},
            {"id": "codex", "plan": "pro", "error": None,
             "windows": [{"kind": "weekly", "usedPercent": 6, "resetsAt": 4_000_000_000_000}]},
        ]

    async def __call__(self):
        self.append(True)
        return self.next


@pytest.fixture
def limit_loads():
    return LimitLoads()


class FakeSpeech:
    """Recognises every voice message as `text`, or raises `text` when it is an exception."""

    def __init__(self):
        self.text = "Сделай commit и открой pull request"
        self.calls = []

    async def transcribe(self, data, filename):
        self.calls.append((data, filename))
        if isinstance(self.text, Exception):
            raise self.text
        return self.text


@pytest.fixture
def speech():
    return FakeSpeech()


@pytest.fixture
def env(tmp_path, parser, clock, rendered, limit_loads, speech):
    agent, tg = FakeAgent(), FakeTelegram()
    store = Store(tmp_path / "bot.sqlite3")

    async def render(path):
        rendered.append(path)
        return b"png"

    async def no_sleep(seconds):
        pass

    bridge = Bridge(
        agent, store, tg, default_workdir="/home", parse=parser.parse,
        render=render, clock=clock, sleep=no_sleep, load_limits=limit_loads,
        transcribe=speech.transcribe,
    )
    return bridge, agent, store, tg


async def test_new_topic_asks_for_task(env):
    bridge, agent, store, tg = env
    await bridge.topic_created(7, "Fix tests")

    assert store.get(7).workdir == "/home"
    assert tg.sent[-1][0] == 7
    assert "Опишите задачу" in tg.sent[-1][1]


async def test_messages_accumulate_task_without_starting(env):
    bridge, agent, store, tg = env
    await bridge.topic_created(7, "Fix tests")
    await bridge.text(7, "Почини тесты")
    await bridge.text(7, "Не трогай миграции")

    assert agent.calls == []
    assert store.get(7).task == "Почини тесты\nНе трогай миграции"


async def test_check_start_settings_shows_how_session_will_start(env, tmp_path):
    bridge, agent, store, tg = env
    await bridge.topic_created(7, "Fix tests")
    await bridge.command(7, "workdir", str(tmp_path))
    await bridge.callback(7, "agent:profile-2")
    await bridge.text(7, "Почини тесты")
    await bridge.command(7, "check_start_settings")

    text = tg.sent[-1][1]
    for expected in ("codex", str(tmp_path), "Fix tests", "Почини тесты"):
        assert expected in text
    assert tg.sent[-1][2] == SETTINGS_BUTTONS
    assert agent.calls == []


async def test_check_start_settings_defaults_and_empty_task(env):
    bridge, agent, store, tg = env
    await bridge.command(7, "check_start_settings")

    text = tg.sent[-1][1]
    assert "claude-code" in text and "/home" in text and "не задана" in text


async def test_start_creates_titled_session_and_clears_task(env, tmp_path):
    bridge, agent, store, tg = env
    await bridge.topic_created(7, "Fix tests")
    await bridge.command(7, "workdir", str(tmp_path))
    await bridge.text(7, "Почини тесты")
    await bridge.command(7, "start")

    assert ("create", "Почини тесты", str(tmp_path), "profile-1") in agent.calls
    assert ("title", "conv-new", "Fix tests") in agent.calls
    topic = store.get(7)
    assert topic.conversation_id == "conv-new"
    assert not topic.task
    assert "conv-new" in tg.sent[-1][1]


async def test_start_without_task_is_refused(env):
    bridge, agent, store, tg = env
    await bridge.topic_created(7, "x")
    await bridge.command(7, "start")

    assert agent.calls == []
    assert "опишите задачу" in tg.sent[-1][1].lower()


async def test_start_when_session_runs_is_refused(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await bridge.command(7, "start")

    assert agent.calls == []
    assert "уже запущена" in tg.sent[-1][1]


async def test_clear_task(env):
    bridge, agent, store, tg = env
    await bridge.text(7, "старое")
    await bridge.command(7, "clear_task")
    await bridge.text(7, "новое")

    assert store.get(7).task == "новое"


async def test_next_messages_go_to_bound_conversation(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await bridge.text(7, "ещё")

    assert agent.calls == [("send", "conv-1", "ещё")]


async def test_unknown_topic_collects_task_with_default_workdir(env):
    bridge, agent, store, tg = env
    await bridge.text(8, "Задача")
    await bridge.command(8, "start")

    assert ("create", "Задача", "/home", "profile-1") in agent.calls
    assert not any(c[0] == "title" for c in agent.calls)
    assert store.get(8).conversation_id == "conv-new"


async def test_general_topic_only_gets_a_hint(env):
    bridge, agent, store, tg = env
    await bridge.text(None, "привет")
    await bridge.command(None, "pause")

    assert agent.calls == []
    assert len(tg.sent) == 2


async def test_workdir_cannot_change_after_start(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await bridge.command(7, "workdir", "/other")

    assert store.get(7).workdir is None
    assert "уже запущена" in tg.sent[-1][1]


@pytest.mark.parametrize("name", ["pause", "interrupt", "run"])
async def test_control_commands_act_on_topic_conversation(env, name):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await bridge.command(7, name)

    assert agent.calls == [(name, "conv-1")]


async def test_sessions_lists_unbound_unarchived_conversations(env):
    bridge, agent, store, tg = env
    agent.conversations = [
        {"id": "conv-1", "title": "Bound", "execution_status": "idle", "tags": {}},
        {"id": "conv-2", "title": "Free", "execution_status": "running", "tags": {}},
        {"id": "conv-3", "title": "Old", "execution_status": "idle", "tags": {"archived": "true"}},
        {"id": "conv-4", "title": "Done", "execution_status": "finished", "tags": {}},
    ]
    store.bind(7, "conv-1")
    await bridge.command(None, "sessions")

    thread, text, buttons = tg.sent[-1]
    assert thread is None
    assert "Free" in text and "Bound" not in text and "Old" not in text and "Done" not in text
    assert buttons == [("Free", "open:conv-2")]


async def test_open_topic_binds_from_latest_event(env):
    bridge, agent, store, tg = env
    agent.conversations = [{"id": "conv-2", "title": "Free", "execution_status": "idle", "tags": {}}]
    await bridge.open_topic("conv-2")

    topic = store.by_conversation("conv-2")
    assert tg.created_topic == "Free"
    assert topic.thread_id == 101
    assert topic.last_ts == "2026-12-03T09:00:00"


async def test_closing_topic_pauses_conversation(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await bridge.topic_closed(7)

    assert agent.calls == [("pause", "conv-1")]


async def test_poll_forwards_new_events_and_moves_cursor(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1", last_ts="2026-12-03T10:00:00")
    agent.events["conv-1"] = [
        {"kind": "MessageEvent", "source": "agent", "timestamp": "2026-12-03T10:00:00",
         "llm_message": {"content": [{"type": "text", "text": "старое"}]}},
        {"kind": "SystemPromptEvent", "source": "agent", "timestamp": "2026-12-03T10:00:01"},
        {"kind": "MessageEvent", "source": "agent", "timestamp": "2026-12-03T10:00:02",
         "llm_message": {"content": [{"type": "text", "text": "x" * 5000}]}},
    ]
    await bridge.poll_once()

    assert [t for t, _, _ in tg.sent] == [7, 7]
    assert "старое" not in "".join(text for _, text, _ in tg.sent)
    assert store.get(7).last_ts == "2026-12-03T10:00:02"


async def test_relative_workdir_resolves_against_default(tmp_path):
    (tmp_path / "programs" / "demo-project").mkdir(parents=True)
    store = Store(tmp_path / "bot.sqlite3")
    bridge = Bridge(FakeAgent(), store, FakeTelegram(), default_workdir=str(tmp_path))
    await bridge.topic_created(7, "demo-project")
    await bridge.command(7, "workdir", "programs/demo-project")

    assert store.get(7).workdir == str(tmp_path / "programs" / "demo-project")


async def test_missing_workdir_is_rejected(env, tmp_path):
    bridge, agent, store, tg = env
    await bridge.topic_created(7, "x")
    await bridge.command(7, "workdir", str(tmp_path / "nope"))

    assert store.get(7).workdir == "/home"
    assert "не найдена" in tg.sent[-1][1]


async def test_deleted_session_deletes_its_topic(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.deleted.add("conv-1")
    await bridge.poll_once()
    await bridge.poll_once()

    assert tg.deleted_topics == [7]
    assert store.get(7) is None
    assert tg.sent == []


async def test_archived_session_deletes_its_topic(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.conversations = [{"id": "conv-1", "execution_status": "idle", "tags": {"archived": "true"}}]
    agent.events["conv-1"] = [{"kind": "MessageEvent", "source": "agent", "timestamp": "2026-12-03T10:00:00",
                               "llm_message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}}]
    await bridge.poll_once()

    assert tg.deleted_topics == [7]
    assert store.get(7) is None
    assert tg.sent == []


async def test_message_to_deleted_session_deletes_its_topic(env, parser):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.deleted.add("conv-1")
    await bridge.text(7, "Задача заново")

    assert tg.deleted_topics == [7]
    assert store.get(7) is None
    assert parser.calls == []
    assert not any(c[0] == "create" for c in agent.calls)


async def test_poll_forgets_deleted_topic(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1", last_ts="2026-12-03T10:00:00")
    tg.gone.add(7)
    agent.events["conv-1"] = [
        {"kind": "MessageEvent", "source": "agent", "timestamp": "2026-12-03T10:00:02",
         "llm_message": {"content": [{"type": "text", "text": "ответ"}]}},
    ]
    await bridge.poll_once()

    assert store.get(7) is None
    assert tg.deleted_topics == []
    assert not any(c[0] in ("pause", "send") for c in agent.calls)


LIVE = {
    "id": "conv-1",
    "supports_runtime_model_switch": True,
    "current_model_id": "opus",
    "available_models": [{"model_id": "opus", "name": "Opus"}, {"model_id": "sonnet", "name": "Sonnet"}],
    "current_effort": "medium",
    "available_efforts": [{"value": "medium", "name": "Medium"}, {"value": "high", "name": "High"}],
}


async def test_agent_picker_marks_active_profile(env):
    bridge, agent, store, tg = env
    await bridge.topic_created(7, "x")
    await bridge.command(7, "agent")

    assert tg.sent[-1][2] == [("claude-code ✓", "agent:profile-1"), ("codex", "agent:profile-2")]


async def test_chosen_agent_is_used_for_new_session(env):
    bridge, agent, store, tg = env
    await bridge.topic_created(7, "x")
    await bridge.callback(7, "agent:profile-2")
    await bridge.command(7, "agent")
    await bridge.text(7, "Почини тесты")
    await bridge.command(7, "start")

    assert ("create", "Почини тесты", "/home", "profile-2") in agent.calls
    picker = next(buttons for _, _, buttons in tg.sent if buttons)
    assert picker[1] == ("codex ✓", "agent:profile-2")
    assert "codex" in tg.sent[-1][1]


async def test_agent_cannot_change_after_start(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await bridge.command(7, "agent")
    await bridge.callback(7, "agent:profile-2")

    assert store.get(7).profile_id is None
    assert all("нельзя" in text for _, text, _ in tg.sent)


async def test_model_picker_switches_model(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.conversations = [LIVE]
    await bridge.command(7, "model")
    assert tg.sent[-1][2] == [("opus ✓", "model:opus"), ("sonnet", "model:sonnet")]

    await bridge.callback(7, "model:sonnet")
    assert agent.calls == [("model", "conv-1", "sonnet")]
    assert "sonnet" in tg.sent[-1][1]


async def test_effort_picker_switches_effort(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.conversations = [LIVE]
    await bridge.command(7, "effort")
    assert tg.sent[-1][2] == [("Medium ✓", "effort:medium"), ("High", "effort:high")]

    await bridge.callback(7, "effort:high")
    assert agent.calls == [("effort", "conv-1", "high")]


async def test_model_switch_needs_running_session(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.conversations = [{"id": "conv-1", "supports_runtime_model_switch": False, "available_models": []}]
    await bridge.command(7, "model")
    await bridge.command(7, "effort")

    assert len(tg.sent) == 2
    assert all("когда сессия работает" in text for _, text, _ in tg.sent)
    assert all(buttons is None for _, _, buttons in tg.sent)


async def test_model_without_session_asks_for_task(env):
    bridge, agent, store, tg = env
    await bridge.callback(7, "model:sonnet")

    assert agent.calls == []
    assert "нет сессии" in tg.sent[-1][1]


async def test_poll_shows_typing_only_while_running(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    store.bind(8, "conv-2")
    agent.conversations = [
        {"id": "conv-1", "execution_status": "running"},
        {"id": "conv-2", "execution_status": "idle"},
    ]
    await bridge.poll_once()

    assert tg.typed == [7]


async def test_receipt_marks_seen_then_done():
    reactions = []

    async def react(emoji):
        reactions.append(emoji)

    async def action():
        assert reactions == ["👀"]

    await with_receipt(react, action)
    assert reactions == ["👀", "👌"]


async def test_receipt_keeps_seen_on_failure():
    reactions = []

    async def react(emoji):
        reactions.append(emoji)

    async def action():
        raise RuntimeError("agent down")

    with pytest.raises(RuntimeError):
        await with_receipt(react, action)
    assert reactions == ["👀"]


async def test_reaction_errors_do_not_block_the_action():
    done = []

    async def react(emoji):
        raise RuntimeError("reactions disabled")

    async def action():
        done.append(True)

    await with_receipt(react, action)
    assert done == [True]


async def test_text_before_start_is_parsed_into_settings(env, parser, tmp_path):
    bridge, agent, store, tg = env
    text = "Запусти кодекс в папке демо проект, почини тесты"
    parser.parsed = {"workdir": str(tmp_path), "agent": "codex", "task": "Почини тесты"}
    await bridge.topic_created(7, "x")
    await bridge.text(7, text)

    topic = store.get(7)
    assert (topic.workdir, topic.profile_name, topic.task) == (str(tmp_path), "codex", "Почини тесты")
    assert parser.calls == [(text, ["claude-code", "codex"])]
    assert tg.sent[-1][2] == SETTINGS_BUTTONS
    assert agent.calls == []


async def test_unknown_folder_and_agent_keep_defaults(env, parser):
    bridge, agent, store, tg = env
    parser.parsed = {"workdir": "/no/such/dir", "agent": "jupiter", "task": "икс"}
    await bridge.text(7, "папка марс агент юпитер задача икс")

    topic = store.get(7)
    assert (topic.workdir, topic.profile_id, topic.task) == ("/home", None, "икс")
    notes = " ".join(text for _, text, _ in tg.sent)
    assert "/no/such/dir" in notes and "jupiter" in notes


async def test_parse_failure_keeps_whole_text_as_task(env, parser):
    bridge, agent, store, tg = env
    parser.parsed = RuntimeError("claude unavailable")
    await bridge.text(7, "просто задача")

    assert store.get(7).task == "просто задача"


async def test_text_in_running_session_is_not_parsed(env, parser):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await bridge.text(7, "добавь тест")

    assert agent.calls == [("send", "conv-1", "добавь тест")]
    assert parser.calls == []


async def test_settings_buttons_run_the_same_actions(env):
    bridge, agent, store, tg = env
    await bridge.topic_created(7, "Fix tests")
    await bridge.text(7, "старое")
    await bridge.callback(7, "do:clear_task")
    assert store.get(7).task is None

    await bridge.text(7, "Почини тесты")
    await bridge.callback(7, "do:check_start_settings")
    assert "Почини тесты" in tg.sent[-1][1]

    await bridge.callback(7, "do:start")
    assert ("create", "Почини тесты", "/home", "profile-1") in agent.calls
    await bridge.callback(7, "do:start")
    assert "уже запущена" in tg.sent[-1][1]


CACHE_QUESTION = {
    "type": "object",
    "properties": {
        "question_0": {
            "type": "string",
            "title": "Кэш",
            "oneOf": [
                {"const": "Redis", "title": "Redis", "description": "быстрее"},
                {"const": "SQLite", "title": "SQLite"},
            ],
        },
        "question_0_custom": {"type": "string", "title": "Other"},
    },
}
TWO_QUESTIONS = {
    "type": "object",
    "properties": {
        **CACHE_QUESTION["properties"],
        "question_1": {
            "type": "array",
            "title": "Проверки",
            "description": "Что проверить?",
            "items": {"anyOf": [{"const": "Тесты", "title": "Тесты"}, {"const": "Линтер", "title": "Линтер"}]},
        },
    },
}


def _question(schema, request_id="ask-1", ts="2026-12-03T10:00:01"):
    return {
        "kind": "ACPElicitationRequestEvent",
        "id": request_id,
        "timestamp": ts,
        "source": "agent",
        "message": "Какую базу использовать для кэша?",
        "requested_schema": schema,
    }


def _answer(action, content=None, ts="2026-12-03T10:00:09"):
    return {
        "kind": "ACPElicitationResponseEvent",
        "id": f"answer-{ts}",
        "timestamp": ts,
        "source": "user",
        "request_id": "ask-1",
        "action": action,
        "content": content,
    }


async def _asked(env, schema):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1", last_ts="2026-12-03T10:00:00")
    agent.events["conv-1"] = [_question(schema)]
    await bridge.poll_once()
    return [message_id for message_id, (thread, _, buttons) in enumerate(tg.sent, start=1001) if buttons]


async def test_a_question_comes_with_option_buttons(env):
    bridge, agent, store, tg = env
    [message_id] = await _asked(env, CACHE_QUESTION)

    thread_id, text, buttons = tg.sent[message_id - 1001]
    assert thread_id == 7
    assert text.startswith("❓ Кэш\nКакую базу использовать для кэша?")
    assert [label for label, _ in buttons[0]] == ["Redis", "SQLite"]
    assert buttons[-1] == [("Пропустить", buttons[-1][0][1])]


async def test_one_tap_answers_a_single_question(env):
    bridge, agent, store, tg = env
    [message_id] = await _asked(env, CACHE_QUESTION)

    await bridge.callback(7, tg.sent[message_id - 1001][2][0][0][1])

    assert agent.calls == [("respond", "conv-1", "ask-1", "accept", {"question_0": "Redis"})]
    text, buttons = tg.edits[message_id]
    assert text.endswith("✅ Выбрано: Redis")
    assert buttons is None


async def test_every_question_is_answered_before_sending(env):
    bridge, agent, store, tg = env
    first, second = await _asked(env, TWO_QUESTIONS)

    await bridge.callback(7, tg.sent[first - 1001][2][0][1][1])  # SQLite
    assert agent.calls == []
    checks = tg.sent[second - 1001][2]
    await bridge.callback(7, checks[0][0][1])  # Тесты
    await bridge.callback(7, checks[0][1][1])  # Линтер
    assert tg.edits[second][1][0] == [("✓ Тесты", checks[0][0][1]), ("✓ Линтер", checks[0][1][1])]
    await bridge.callback(7, checks[1][0][1])  # Готово

    assert agent.calls == [
        ("respond", "conv-1", "ask-1", "accept", {"question_0": "SQLite", "question_1": ["Тесты", "Линтер"]})
    ]
    assert tg.edits[second][0].endswith("✅ Выбрано: Тесты, Линтер")


async def test_a_reply_to_the_question_is_the_own_answer(env):
    bridge, agent, store, tg = env
    [message_id] = await _asked(env, CACHE_QUESTION)

    await bridge.text(7, "Memcached", reply_to=message_id)

    assert agent.calls == [("respond", "conv-1", "ask-1", "accept", {"question_0_custom": "Memcached"})]
    assert tg.edits[message_id][0].endswith("✅ Ответ: Memcached")


async def test_an_ordinary_message_still_goes_to_the_session(env):
    bridge, agent, store, tg = env
    await _asked(env, CACHE_QUESTION)

    await bridge.text(7, "Стоп, делай по-другому", reply_to=7)

    assert agent.calls == [("send", "conv-1", "Стоп, делай по-другому")]


async def test_skip_declines_the_question(env):
    bridge, agent, store, tg = env
    first, second = await _asked(env, TWO_QUESTIONS)

    await bridge.callback(7, tg.sent[second - 1001][2][-1][0][1])

    assert agent.calls == [("respond", "conv-1", "ask-1", "decline", None)]
    assert tg.edits[first][0].endswith("⏭ Пропущено")
    assert tg.edits[second][1] is None


async def test_an_answer_given_in_canvas_closes_the_telegram_question(env):
    bridge, agent, store, tg = env
    [message_id] = await _asked(env, CACHE_QUESTION)

    agent.events["conv-1"] = [_answer("accept", {"question_0": "SQLite"})]
    await bridge.poll_once()
    await bridge.callback(7, tg.sent[message_id - 1001][2][0][0][1])

    assert tg.edits[message_id] == (tg.edits[message_id][0], None)
    assert tg.edits[message_id][0].endswith("✅ Ответ: SQLite")
    assert agent.calls == []
    assert tg.sent[-1][1] == "Вопрос уже закрыт."


async def test_a_cancelled_question_says_so(env):
    bridge, agent, store, tg = env
    [message_id] = await _asked(env, CACHE_QUESTION)

    agent.events["conv-1"] = [_answer("cancel")]
    await bridge.poll_once()

    assert tg.edits[message_id][0].endswith("⊘ Вопрос отменён")


async def test_a_question_closed_on_the_server_is_reported(env):
    bridge, agent, store, tg = env
    [message_id] = await _asked(env, CACHE_QUESTION)
    agent.closed_questions.add("ask-1")

    await bridge.callback(7, tg.sent[message_id - 1001][2][0][0][1])

    assert tg.sent[-1][1] == "Вопрос уже закрыт."


def user_event(text, ts):
    return {"kind": "MessageEvent", "source": "user", "timestamp": ts,
            "llm_message": {"role": "user", "content": [{"type": "text", "text": text}]}}


async def test_message_written_in_canvas_is_shown_in_topic(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1", last_ts="2026-12-03T10:00:00")
    agent.events["conv-1"] = [user_event("Проверь логи", "2026-12-03T10:00:01")]
    await bridge.poll_once()

    assert tg.sent == [(7, "👤 Canvas: Проверь логи", None)]


async def test_message_sent_from_telegram_is_not_echoed(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1", last_ts="2026-12-03T10:00:00")
    await bridge.text(7, "да")
    agent.events["conv-1"] = [
        user_event("да", "2026-12-03T10:00:01"),
        user_event("да", "2026-12-03T10:00:02"),
    ]
    await bridge.poll_once()

    assert [text for _, text, _ in tg.sent] == ["👤 Canvas: да"]


async def test_start_task_is_not_echoed(env):
    bridge, agent, store, tg = env
    await bridge.text(7, "Почини тесты")
    await bridge.command(7, "start")
    sent_before = len(tg.sent)
    store.set_last_ts(7, "2026-12-03T10:00:00")
    agent.events["conv-new"] = [user_event("Почини тесты", "2026-12-03T10:00:01")]
    await bridge.poll_once()

    assert len(tg.sent) == sent_before


# --- Helpers for agent events -------------------------------------------------

def step(call_id, title, status, ts, content=None):
    return {"kind": "ACPToolCallEvent", "source": "agent", "tool_call_id": call_id, "title": title,
            "status": status, "timestamp": ts, "content": content or []}


def agent_says(text, ts):
    return {"kind": "MessageEvent", "source": "agent", "timestamp": ts,
            "llm_message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def status(value, ts):
    return {"kind": "ConversationStateUpdateEvent", "source": "environment", "key": "execution_status",
            "value": value, "timestamp": ts}


def suggestions(value, ts):
    return {"kind": "ConversationStateUpdateEvent", "source": "environment", "key": "reply_suggestions",
            "value": value, "timestamp": ts}


async def poll_with(bridge, agent, *events):
    agent.events["conv-1"] = list(events)
    await bridge.poll_once()


def texts(tg):
    return [text for _, text, _ in tg.sent]


# --- Live progress -------------------------------------------------------------

async def test_steps_of_a_turn_share_one_message(env, clock):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.conversations = [{"id": "conv-1", "execution_status": "running"}]
    await poll_with(
        bridge, agent,
        step("a", "Read api.py", "pending", "2026-12-03T10:00:01"),
        step("a", "Read api.py", "completed", "2026-12-03T10:00:02"),
        step("b", "pytest tests/", "pending", "2026-12-03T10:00:03"),
    )

    assert len(tg.sent) == 1
    thread, text, _ = tg.sent[0]
    assert thread == 7
    assert text.startswith("⏳ Работает · 2 шага · сейчас: pytest tests/")
    assert "✓ Read api.py" in text and "⏳ pytest tests/" in text
    assert any(e["type"] == "expandable_blockquote" for e in tg.entities[1001])

    clock.now += 60
    await poll_with(bridge, agent, step("c", "Edit api.py", "pending", "2026-12-03T10:00:04"))

    assert len(tg.sent) == 1
    assert tg.edits[1001][0].startswith("⏳ Работает · 3 шага · сейчас: Edit api.py")


async def test_progress_edits_are_throttled(env, clock):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.conversations = [{"id": "conv-1", "execution_status": "running"}]
    await poll_with(bridge, agent, step("a", "one", "pending", "2026-12-03T10:00:01"))
    clock.now += 1
    await poll_with(bridge, agent, step("b", "two", "pending", "2026-12-03T10:00:02"))
    assert tg.edit_count == 0

    clock.now += 10
    await poll_with(bridge, agent)
    assert tg.edit_count == 1
    assert "2 шага" in tg.edits[1001][0]


async def test_turn_end_closes_progress_and_says_whose_turn(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await poll_with(
        bridge, agent,
        step("a", "one", "completed", "2026-12-03T10:00:00"),
        agent_says("**Готово**", "2026-12-03T10:00:30"),
        step("b", "two", "completed", "2026-12-03T10:01:00"),
        step("c", "three", "failed", "2026-12-03T10:04:00"),
        status("finished", "2026-12-03T10:04:01"),
    )

    assert [text.split("\n")[0] for text in texts(tg)] == ["✓ 1 шаг", "🤖 Готово", "✅ 2 шага · 3 мин",
                                                          "✅ Готово — ждёт вас"]
    assert "✗ three" in texts(tg)[2]
    assert {"type": "bold", "offset": 3, "length": 6} in tg.entities[1002]  # 🤖 is two UTF-16 units


async def test_agent_plan_is_shown_in_progress(env, clock):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    plan = {"kind": "ACPPlanEvent", "source": "agent", "timestamp": "2026-12-03T10:00:00", "entries": [
        {"content": "Найти запрос", "status": "completed", "priority": "high"},
        {"content": "Добавить индексы", "status": "in_progress", "priority": "high"},
        {"content": "Прогнать тесты", "status": "pending", "priority": "high"},
    ]}
    await poll_with(bridge, agent, plan, step("a", "one", "pending", "2026-12-03T10:00:01"))

    text = tg.sent[0][1]
    assert "☑ Найти запрос\n▶ Добавить индексы\n◻ Прогнать тесты" in text


async def test_pause_and_confirmation_are_announced(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await poll_with(bridge, agent, status("paused", "2026-12-03T10:00:00"),
                    status("waiting_for_confirmation", "2026-12-03T10:00:01"))

    assert texts(tg) == ["⏸ На паузе", "🙋 Ждёт подтверждения"]


# --- Images and mockups --------------------------------------------------------

async def test_step_images_are_sent_as_photos(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    image = {"type": "content", "content": {"type": "image", "data": "aGVsbG8=", "mime_type": "image/png"}}
    await poll_with(bridge, agent, step("a", "screenshot", "completed", "2026-12-03T10:00:00", [image]))

    assert tg.photos == [(7, b"hello")]


async def test_mentioned_mockup_is_sent_as_png_and_html(env, tmp_path, rendered):
    bridge, agent, store, tg = env
    mockup = tmp_path / ".agent" / "tasks" / "report" / "mockups" / "screen.html"
    mockup.parent.mkdir(parents=True)
    mockup.write_text("<html></html>")
    store.bind(7, "conv-1")
    agent.conversations = [{"id": "conv-1", "execution_status": "idle", "workspace": {"working_dir": str(tmp_path)}}]
    say = "Макет: `.agent/tasks/report/mockups/screen.html`, ещё `.agent/tasks/report/mockups/nope.html`"
    await poll_with(bridge, agent, agent_says(say, "2026-12-03T10:00:00"))
    await poll_with(bridge, agent, agent_says(say, "2026-12-03T10:00:01"))

    assert rendered == [str(mockup)]
    assert tg.photos == [(7, b"png")]
    assert tg.files == [(7, "screen.html", b"<html></html>")]


# --- Reply suggestions ---------------------------------------------------------

REPLIES = [{"text": "Выкатывай", "send": True}, {"text": "Сначала покажи diff", "send": True},
           {"text": "Сделай так: ", "send": False}]


async def test_reply_suggestions_become_buttons_under_last_agent_message(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await poll_with(bridge, agent, agent_says("Выкатить?", "2026-12-03T10:00:00"),
                    status("finished", "2026-12-03T10:00:01"), suggestions(REPLIES, "2026-12-03T10:00:02"))

    assert tg.buttons[1001] == [("Выкатывай", "rs:0"), ("Сначала покажи diff", "rs:1"),
                                ("✏️ Сделай так:", "copy:Сделай так: ")]

    await bridge.callback(7, "rs:1")

    assert agent.calls == [("send", "conv-1", "Сначала покажи diff")]
    assert tg.buttons[1001] is None
    assert tg.sent[-1][1] == "↩️ Сначала покажи diff"

    await bridge.callback(7, "rs:0")
    assert len(agent.calls) == 1
    assert "устарели" in tg.sent[-1][1]


async def test_typed_reply_removes_suggestion_buttons(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await poll_with(bridge, agent, agent_says("Выкатить?", "2026-12-03T10:00:00"),
                    suggestions(REPLIES, "2026-12-03T10:00:01"))
    await bridge.text(7, "Нет")

    assert tg.buttons[1001] is None


async def test_suggestions_without_agent_message_get_their_own(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await poll_with(bridge, agent, suggestions(REPLIES[:1], "2026-12-03T10:00:00"))

    assert tg.sent[-1] == (7, "Варианты ответа:", [("Выкатывай", "rs:0")])


# --- General: session summary and server availability --------------------------

async def poll_and_summarize(bridge):
    await bridge.poll_once()
    await bridge.update_summary()


async def test_session_without_status_is_listed_and_counted(env):
    bridge, agent, _store, tg = env
    agent.conversations = [{"id": "legacy", "title": "Legacy", "tags": {}}]
    await poll_and_summarize(bridge)
    assert "1 сессия без темы" in tg.sent[-1][1]

    await bridge.command(None, "sessions")
    assert tg.sent[-1][2] == [("Legacy", "open:legacy")]


async def test_pinned_summary_lists_topic_sessions_and_updates_on_change(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1", title="Парсеры")
    store.bind(8, "conv-2", title="Отчёт")
    agent.conversations = [
        {"id": "conv-1", "title": "Парсеры", "execution_status": "finished", "tags": {}},
        {"id": "conv-2", "title": "Отчёт", "execution_status": "running", "tags": {}},
        {"id": "conv-3", "title": "Без темы", "execution_status": "idle", "tags": {}},
        {"id": "conv-4", "title": "Закончена", "execution_status": "finished", "tags": {}},
    ]
    await poll_and_summarize(bridge)

    general = [(mid, text) for mid, (thread, text, _) in enumerate(tg.sent, start=1001) if thread is None]
    assert len(general) == 1
    summary_id, text = general[0]
    assert tg.pinned == [summary_id]
    assert "🟡 Парсеры — ждёт вас" in text and "🟢 Отчёт — работает" in text
    assert "Без темы" not in text and "1 сессия без темы" in text
    links = [e["url"] for e in tg.entities[summary_id] if e["type"] == "text_link"]
    assert links == ["https://t.me/c/1/7", "https://t.me/c/1/8"]

    await poll_and_summarize(bridge)
    assert summary_id not in tg.edits

    agent.conversations[1]["execution_status"] = "paused"
    await poll_and_summarize(bridge)
    assert "⏸ Отчёт — на паузе" in tg.edits[summary_id][0]
    assert len([t for t, _, _ in tg.sent if t is None]) == 1


async def test_unreachable_server_is_reported_once_each_way(env, caplog):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.down = True
    await bridge.poll_once()
    await bridge.poll_once()

    assert [text for thread, text, _ in tg.sent if thread is None] == [
        "🔴 Agent Server недоступен — сообщения в сессии пока не доходят. Напишу, когда он вернётся."
    ]
    assert len([r for r in caplog.records if "unreachable" in r.getMessage()]) == 1
    assert not any(r.exc_info for r in caplog.records)

    agent.down = False
    await bridge.poll_once()
    await bridge.poll_once()
    assert [text for thread, text, _ in tg.sent if thread is None][1:] == ["🟢 Agent Server снова доступен."]
    assert len([text for thread, text, _ in tg.sent if "снова доступен" in text]) == 1


def test_errors_are_explained_in_plain_words():
    request = httpx.Request("POST", "http://agent/api")
    down = httpx.ConnectError("All connection attempts failed", request=request)
    assert error_text(down) == "⚠️ Не отправлено: Agent Server недоступен. Повторите, когда он вернётся."
    failed = httpx.HTTPStatusError("boom", request=request, response=httpx.Response(500, request=request))
    assert error_text(failed) == "⚠️ Agent Server ответил ошибкой 500."
    assert error_text(ValueError("bad")) == "⚠️ ValueError: bad"


# --- Attachments ---------------------------------------------------------------

async def test_photo_goes_to_the_agent_as_an_image(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await bridge.photo(7, b"hello", "Вот так сейчас")

    assert agent.calls == [("send", "conv-1", "Вот так сейчас", ["data:image/jpeg;base64,aGVsbG8="])]


async def test_file_is_uploaded_to_the_session_folder(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.conversations = [{"id": "conv-1", "execution_status": "idle", "workspace": {"working_dir": "/repo"}}]
    await bridge.file(7, "отчёт 1.pdf", b"%PDF", "Посмотри")

    assert agent.uploads == [("/repo/отчёт_1.pdf", b"%PDF")]
    assert agent.calls == [("send", "conv-1", "Посмотри\n\nФайлы: /repo/отчёт_1.pdf")]


async def test_attachment_before_start_is_added_to_the_task(env):
    bridge, agent, store, tg = env
    await bridge.topic_created(7, "x")
    await bridge.file(7, "a.txt", b"data", None)
    await bridge.photo(7, b"img", None)

    assert [path for path, _ in agent.uploads][0] == "/home/a.txt"
    assert agent.uploads[1][0].startswith("/home/photo-") and agent.uploads[1][0].endswith(".jpg")
    assert store.get(7).task.splitlines() == [f"Файл: {path}" for path, _ in agent.uploads]


async def ogg():
    return b"ogg"


async def test_voice_is_recognised_shown_and_sent_to_the_session(env, speech):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await bridge.voice(7, ogg, "voice.ogg")

    assert speech.calls == [(b"ogg", "voice.ogg")]
    assert tg.sent[-1][:2] == (7, "🎤 Сделай commit и открой pull request")
    assert agent.calls == [("send", "conv-1", "Сделай commit и открой pull request")]


async def test_voice_before_start_goes_to_the_task_like_text(env, parser):
    bridge, agent, store, tg = env
    await bridge.topic_created(7, "x")
    await bridge.voice(7, ogg, "voice.ogg")

    assert parser.calls[-1][0] == "Сделай commit и открой pull request"
    assert store.get(7).task == "Сделай commit и открой pull request"


async def test_silent_voice_is_not_sent(env, speech):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    speech.text = "  "
    await bridge.voice(7, ogg, "voice.ogg")

    assert agent.calls == []
    assert tg.sent[-1][1] == "🎤 Не расслышал — повторите или напишите текстом."


async def test_voice_reply_answers_the_question_like_text(env, speech):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    replies = []

    async def answer_by_reply(thread_id, reply_to, text):
        replies.append((thread_id, reply_to, text))
        return True

    bridge._answer_by_reply = answer_by_reply
    await bridge.voice(7, ogg, "voice.ogg", reply_to=55)

    assert replies == [(7, 55, "Сделай commit и открой pull request")]
    assert agent.calls == []


async def test_recognised_voice_waits_while_another_message_is_handled(env, speech):
    # Recognition runs beside other messages, but its text is handled only between them,
    # so a voice reply and a button press cannot both answer one question.
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    async with bridge.handling:
        task = asyncio.create_task(bridge.voice(7, ogg, "voice.ogg"))
        for _ in range(5):
            await asyncio.sleep(0)
        assert speech.calls and agent.calls == [] and tg.sent == []
    await task

    assert agent.calls == [("send", "conv-1", "Сделай commit и открой pull request")]


async def test_long_voice_shows_a_preview_and_sends_the_whole_text(env, speech):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    speech.text = "я" * 5000
    await bridge.voice(7, ogg, "voice.ogg")

    shown = tg.sent[-1][1]
    assert len(shown) < 4096 and shown.endswith("…")
    assert agent.calls == [("send", "conv-1", "я" * 5000)]


async def test_voice_when_recognition_is_down_says_so(env, speech):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    speech.text = SpeechUnavailable("connect failed")
    await bridge.voice(7, ogg, "voice.ogg")

    assert agent.calls == []
    assert tg.sent[-1][1] == "🎤 Сервер распознавания речи недоступен — напишите текстом."


async def test_new_topic_does_not_promise_voice(env):
    bridge, agent, store, tg = env
    await bridge.topic_created(7, "x")

    assert "голос" not in tg.sent[-1][1]


# --- /context --------------------------------------------------------------------

async def test_context_command_shows_limits_of_the_session_agent(env, limit_loads):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.conversations = [{"id": "conv-1", "current_model_id": "gpt-5", "current_effort": "high", "stats": None,
                            "tags": {"acpserver": "codex"}}]
    await bridge.command(7, "context")

    text = tg.sent[-1][1]
    assert "gpt-5" in text and "high" in text
    assert "Лимиты Codex" in text and "Неделя: 6%" in text and "Claude" not in text


async def test_limits_are_cached_and_survive_a_transient_failure(env, limit_loads, clock):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.conversations = [{"id": "conv-1", "tags": {"acpserver": "codex"}}]
    await bridge.command(7, "context")
    await bridge.command(7, "context")
    assert len(limit_loads) == 1

    clock.now += 600
    limit_loads.next = [{"id": "codex", "error": "rate_limited"}]
    await bridge.command(7, "context")
    assert len(limit_loads) == 2
    assert "Неделя: 6%" in tg.sent[-1][1]


# --- /transfer -------------------------------------------------------------------

TRANSFER_CONV = {
    "id": "conv-1", "title": "Парсеры", "execution_status": "idle",
    "workspace": {"working_dir": "/repo"},
    "launched_agent_profile": {"agent_profile_id": "profile-1"},
}


async def test_transfer_offers_other_agents(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.conversations = [TRANSFER_CONV]
    await bridge.command(7, "transfer")

    assert tg.sent[-1] == (7, "Кому передать задачу? Сейчас: claude-code", [("codex", "tr:profile-2")])


async def test_transfer_moves_the_task_to_a_new_session(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1", title="Парсеры")
    agent.conversations = [TRANSFER_CONV]
    agent.user_events["conv-1"] = [
        {"kind": "MessageEvent", "source": "user", "timestamp": "2026-12-03T10:00:00",
         "llm_message": {"content": [{"type": "text", "text": "Ускорь списки"},
                                     {"type": "image", "image_urls": ["data:image/png;base64,AA=="]}]}},
    ]
    agent.events["conv-1"] = [agent_says("Handoff: .agent/tasks/x/handoff.md", "2026-12-03T10:05:00")]
    agent.handoff = "## Summary\nтесты"
    await bridge.callback(7, "tr:profile-2")
    await asyncio.gather(*bridge.background)

    request = agent.calls[0]
    assert request[:2] == ("send", "conv-1") and "codex" in request[2] and "handoff.md" in request[2]
    # The new session starts empty and gets its first message only after the old one is paused,
    # so the two agents never work in the folder at once.
    create = ("create", None, "/repo", "profile-2")
    _, _, text, images = first = next(c for c in agent.calls if c[:2] == ("send", "conv-new"))
    assert agent.calls.index(create) < agent.calls.index(("pause", "conv-1")) < agent.calls.index(first)
    assert images == ["data:image/png;base64,AA=="]
    for expected in ('"Парсеры" (claude-code → codex)', "Handoff: .agent/tasks/x/handoff.md",
                     "## Summary\nтесты", "Ускорь списки", "[Attached: image 1]"):
        assert expected in text
    assert ("title", "conv-new", "Парсеры") in agent.calls
    assert store.get(7).conversation_id == "conv-new"
    assert store.by_conversation("conv-1") is None
    assert "🔁 Передаю codex" in texts(tg)[0]
    assert texts(tg)[-1].startswith("🚀 Задача передана codex")


async def test_transfer_goes_on_without_a_handoff_reply(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.conversations = [{**TRANSFER_CONV, "execution_status": "running"}]
    await bridge.callback(7, "tr:profile-2")
    await asyncio.gather(*bridge.background)

    first = next(c for c in agent.calls if c[:2] == ("send", "conv-new"))
    assert "did not confirm a handoff update" in first[2]
    assert store.get(7).conversation_id == "conv-new"


# --- Review fixes ------------------------------------------------------------------

async def test_second_transfer_press_does_not_start_another(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.conversations = [TRANSFER_CONV]
    await bridge.callback(7, "tr:profile-2")
    await bridge.callback(7, "tr:profile-2")
    await asyncio.gather(*bridge.background)

    assert len([c for c in agent.calls if c[0] == "create"]) == 1
    assert "Передача уже идёт." in texts(tg)


async def test_old_session_going_away_does_not_delete_a_rebound_topic(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-new")
    await bridge._session_deleted(7, "conv-1")

    assert store.get(7).conversation_id == "conv-new"
    assert tg.deleted_topics == []


@pytest.mark.parametrize("outside", ["../other/.agent/tasks/x/mockups/secret.html", "ABSOLUTE"])
async def test_mockups_outside_the_workspace_are_not_sent(env, tmp_path, outside):
    bridge, agent, store, tg = env
    workspace = tmp_path / "repo"
    secret = tmp_path / "other" / ".agent" / "tasks" / "x" / "mockups" / "secret.html"
    secret.parent.mkdir(parents=True)
    workspace.mkdir()
    secret.write_text("secret")
    path = str(secret) if outside == "ABSOLUTE" else outside
    store.bind(7, "conv-1")
    agent.conversations = [{"id": "conv-1", "execution_status": "idle", "workspace": {"working_dir": str(workspace)}}]
    await poll_with(bridge, agent, agent_says(f"Макет: `{path}`", "2026-12-03T10:00:00"))

    assert tg.files == [] and tg.photos == []


async def test_echo_is_known_before_the_message_reaches_the_server(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    seen = []

    async def on_send():
        seen.append(list(bridge.sent_texts.get("conv-1", [])))

    agent.on_send = on_send
    await bridge.text(7, "ещё")
    assert seen == [["ещё"]]

    agent.down = True
    with pytest.raises(httpx.ConnectError):
        await bridge.text(7, "не дошло")
    assert bridge.sent_texts["conv-1"] == ["ещё"]


async def test_summary_of_many_topics_fits_one_message(env):
    bridge, agent, store, tg = env
    agent.conversations = []
    for n in range(200):
        store.bind(n + 1, f"conv-{n}", title=f"Сессия с длинным названием номер {n}")
        agent.conversations.append({"id": f"conv-{n}", "title": "x", "execution_status": "running", "tags": {}})
    await poll_and_summarize(bridge)

    general = [text for thread, text, _ in tg.sent if thread is None]
    assert len(general) == 1
    assert len(general[0].encode("utf-16-le")) // 2 <= 4096
    assert "… и ещё" in general[0]


async def test_stale_reply_buttons_are_removed_when_pressed(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    await bridge.callback(7, "rs:0", message_id=55)

    assert tg.buttons[55] is None
    assert "устарели" in tg.sent[-1][1]
