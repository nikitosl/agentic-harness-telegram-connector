import sqlite3

from agentic_harness_telegram_connector.store import Store


def test_pending_topic_then_bind_survives_restart(tmp_path):
    db = tmp_path / "bot.sqlite3"
    store = Store(db)
    store.add_pending(7, "Fix tests", "/work")
    store.set_workdir(7, "/other")

    topic = store.get(7)
    assert topic.conversation_id is None
    assert topic.workdir == "/other"

    store.bind(7, "conv-1", last_ts="2026-12-03T10:00:00")
    store.close()

    reopened = Store(db)
    topic = reopened.get(7)
    assert topic.title == "Fix tests"
    assert topic.conversation_id == "conv-1"
    assert topic.last_ts == "2026-12-03T10:00:00"
    assert reopened.by_conversation("conv-1").thread_id == 7
    assert [t.thread_id for t in reopened.bound()] == [7]


def test_bind_creates_unknown_topic_and_updates_last_ts(tmp_path):
    store = Store(tmp_path / "bot.sqlite3")
    store.bind(9, "conv-2", title="Imported")
    store.set_last_ts(9, "2026-12-03T11:00:00")

    topic = store.get(9)
    assert topic.title == "Imported"
    assert topic.last_ts == "2026-12-03T11:00:00"
    assert store.get(10) is None
    assert store.by_conversation("missing") is None


def test_forget_removes_topic(tmp_path):
    store = Store(tmp_path / "bot.sqlite3")
    store.bind(9, "conv-2")
    store.forget(9)

    assert store.get(9) is None
    assert store.by_conversation("conv-2") is None


def test_profile_is_stored_per_topic(tmp_path):
    store = Store(tmp_path / "bot.sqlite3")
    store.add_pending(7, "x", "/work")
    store.set_profile(7, "profile-2", "codex")

    topic = store.get(7)
    assert (topic.profile_id, topic.profile_name) == ("profile-2", "codex")


def test_old_database_gets_profile_columns(tmp_path):
    db = tmp_path / "bot.sqlite3"
    old = sqlite3.connect(db)
    old.execute(
        "CREATE TABLE topics (thread_id INTEGER PRIMARY KEY, title TEXT, workdir TEXT,"
        " conversation_id TEXT UNIQUE, last_ts TEXT)"
    )
    old.execute("INSERT INTO topics VALUES (7, 'x', '/work', 'conv-1', NULL)")
    old.commit()
    old.close()

    topic = Store(db).get(7)
    assert topic.conversation_id == "conv-1"
    assert topic.profile_id is None


def test_task_accumulates_and_clears(tmp_path):
    store = Store(tmp_path / "bot.sqlite3")
    store.append_task(7, "раз", default_workdir="/work")
    store.append_task(7, "два", default_workdir="/work")
    assert store.get(7).task == "раз\nдва"
    assert store.get(7).workdir == "/work"

    store.clear_task(7)
    assert store.get(7).task is None


def test_questions_survive_restart(tmp_path):
    store = Store(tmp_path / "bot.sqlite3")
    qid = store.add_question(7, "conv-1", "ask-1", "Какую базу?", [{"kind": "single"}])
    store.set_question_message(qid, 0, 1001)
    store.update_question(qid, answers={"question_0": "Redis"}, done=[0])
    store.close()

    store = Store(tmp_path / "bot.sqlite3")
    question = store.get_question(qid)
    assert (question.request_id, question.message, question.status) == ("ask-1", "Какую базу?", "open")
    assert question.groups == [{"kind": "single"}]
    assert question.messages == [1001]
    assert (question.answers, question.done) == ({"question_0": "Redis"}, [0])
    assert store.question_by_request("ask-1").id == qid
    assert store.question_by_message(7, 1001) == (qid, 0)
    assert store.question_by_message(8, 1001) is None
    store.update_question(qid, status="decline")
    assert store.get_question(qid).status == "decline"


def test_meta_values_survive_restart(tmp_path):
    store = Store(tmp_path / "bot.sqlite3")
    assert store.get_meta("summary_message_id") is None
    store.set_meta("summary_message_id", "42")
    store.close()

    assert Store(tmp_path / "bot.sqlite3").get_meta("summary_message_id") == "42"
