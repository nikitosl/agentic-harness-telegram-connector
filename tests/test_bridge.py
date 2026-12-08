import httpx
import pytest

from agentic_harness_telegram_connector.agent_client import ConversationNotFound
from agentic_harness_telegram_connector.bridge import Bridge, TopicNotFound, with_receipt
from agentic_harness_telegram_connector.store import Store


class FakeAgent:
    def __init__(self):
        self.calls = []
        self.conversations = []
        self.events = {}
        self.changes = []
        self.diffs = {}
        self.deleted = set()
        self.closed_questions = set()

    async def list_profiles(self):
        return {
            "profiles": [{"id": "profile-1", "name": "claude-code"}, {"id": "profile-2", "name": "codex"}],
            "active_agent_profile_id": "profile-1",
        }

    async def switch_model(self, cid, model):
        self.calls.append(("model", cid, model))

    async def switch_effort(self, cid, effort):
        self.calls.append(("effort", cid, effort))

    async def create_conversation(self, text, workdir, profile_id):
        self.calls.append(("create", text, workdir, profile_id))
        return {"id": "conv-new"}

    async def set_title(self, cid, title):
        self.calls.append(("title", cid, title))

    async def send_message(self, cid, text):
        if cid in self.deleted:
            raise ConversationNotFound(cid)
        self.calls.append(("send", cid, text))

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

    async def git_changes(self, path):
        return self.changes

    async def git_diff(self, path):
        return self.diffs[path]


class FakeTelegram:
    def __init__(self):
        self.sent = []
        self.files = []
        self.next_thread = 100
        self.gone = set()
        self.typed = []
        self.edits = {}
        self.deleted_topics = []

    async def send(self, thread_id, text, buttons=None):
        if thread_id in self.gone:
            raise TopicNotFound(thread_id)
        self.sent.append((thread_id, text, buttons))
        return 1000 + len(self.sent)

    async def edit(self, message_id, text, buttons=None):
        self.edits[message_id] = (text, buttons)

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


@pytest.fixture
def env(tmp_path, parser):
    agent, tg = FakeAgent(), FakeTelegram()
    store = Store(tmp_path / "bot.sqlite3")
    return Bridge(agent, store, tg, default_workdir="/home", parse=parser.parse), agent, store, tg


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
        {"id": "conv-3", "title": "Old", "execution_status": "finished", "tags": {"archived": "true"}},
    ]
    store.bind(7, "conv-1")
    await bridge.command(None, "sessions")

    thread, text, buttons = tg.sent[-1]
    assert thread is None
    assert "Free" in text and "Bound" not in text and "Old" not in text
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
        {"kind": "ACPToolCallEvent", "source": "agent", "timestamp": "2026-12-03T10:00:01"},
        {"kind": "MessageEvent", "source": "agent", "timestamp": "2026-12-03T10:00:02",
         "llm_message": {"content": [{"type": "text", "text": "x" * 5000}]}},
    ]
    await bridge.poll_once()

    assert [t for t, _, _ in tg.sent] == [7, 7]
    assert "старое" not in "".join(text for _, text, _ in tg.sent)
    assert store.get(7).last_ts == "2026-12-03T10:00:02"


async def test_diff_sends_text_or_file(env):
    bridge, agent, store, tg = env
    store.bind(7, "conv-1")
    agent.conversations = [{"id": "conv-1", "workspace": {"working_dir": "/repo"}}]
    await bridge.command(7, "diff")
    assert "Изменений нет" in tg.sent[-1][1]

    agent.changes = [{"status": "UPDATED", "path": "a.txt"}]
    agent.diffs["/repo/a.txt"] = {"original": "one\n", "modified": "one\ntwo\n"}
    await bridge.command(7, "diff")
    assert "+two" in tg.sent[-1][1]

    agent.diffs["/repo/a.txt"] = {"original": "", "modified": "line\n" * 2000}
    await bridge.command(7, "diff")
    assert tg.files[-1][:2] == (7, "changes.diff")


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
