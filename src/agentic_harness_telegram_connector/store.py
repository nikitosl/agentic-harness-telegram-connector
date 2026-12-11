import json
import sqlite3
from dataclasses import dataclass


@dataclass
class Topic:
    thread_id: int
    title: str | None
    workdir: str | None
    conversation_id: str | None
    last_ts: str | None
    profile_id: str | None = None
    profile_name: str | None = None
    task: str | None = None


COLUMNS = "thread_id, title, workdir, conversation_id, last_ts, profile_id, profile_name, task"


@dataclass
class Question:
    """An agent's form question shown in a topic, and the answers picked so far."""

    id: int
    thread_id: int
    conversation_id: str
    request_id: str
    message: str
    groups: list
    messages: list
    answers: dict
    done: list
    status: str  # open, or how it ended: answered / accept / decline / cancel


QUESTION_COLUMNS = "id, thread_id, conversation_id, request_id, message, groups, messages, answers, done, status"
JSON_FIELDS = ("groups", "messages", "answers", "done")


class Store:
    """Forum topic ↔ conversation bindings, kept in SQLite across restarts."""

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS topics (
                thread_id INTEGER PRIMARY KEY,
                title TEXT,
                workdir TEXT,
                conversation_id TEXT UNIQUE,
                last_ts TEXT
            )"""
        )
        existing = {row[1] for row in self.db.execute("PRAGMA table_info(topics)")}
        for column in ("profile_id", "profile_name", "task"):
            if column not in existing:
                self.db.execute(f"ALTER TABLE topics ADD COLUMN {column} TEXT")
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS questions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id INTEGER,
                conversation_id TEXT,
                request_id TEXT UNIQUE,
                message TEXT,
                groups TEXT,
                messages TEXT DEFAULT '[]',
                answers TEXT DEFAULT '{}',
                done TEXT DEFAULT '[]',
                status TEXT DEFAULT 'open'
            )"""
        )
        self.db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        self.db.commit()

    def close(self):
        self.db.close()

    def _write(self, sql, params):
        self.db.execute(sql, params)
        self.db.commit()

    def add_pending(self, thread_id, title, workdir):
        self._write(
            "INSERT OR REPLACE INTO topics (thread_id, title, workdir) VALUES (?, ?, ?)",
            (thread_id, title, workdir),
        )

    def set_workdir(self, thread_id, workdir):
        self._write("UPDATE topics SET workdir = ? WHERE thread_id = ?", (workdir, thread_id))

    def bind(self, thread_id, conversation_id, last_ts=None, title=None):
        self._write(
            """INSERT INTO topics (thread_id, title, conversation_id, last_ts) VALUES (?, ?, ?, ?)
               ON CONFLICT(thread_id) DO UPDATE SET
                 conversation_id = excluded.conversation_id,
                 last_ts = excluded.last_ts,
                 title = COALESCE(excluded.title, topics.title)""",
            (thread_id, title, conversation_id, last_ts),
        )

    def unbind(self, thread_id):
        self._write(
            "UPDATE topics SET conversation_id = NULL, last_ts = NULL WHERE thread_id = ?", (thread_id,)
        )

    def set_profile(self, thread_id, profile_id, profile_name):
        self._write(
            "UPDATE topics SET profile_id = ?, profile_name = ? WHERE thread_id = ?",
            (profile_id, profile_name, thread_id),
        )

    def append_task(self, thread_id, text, default_workdir):
        self._write(
            """INSERT INTO topics (thread_id, workdir, task) VALUES (?, ?, ?)
               ON CONFLICT(thread_id) DO UPDATE SET
                 task = COALESCE(topics.task || char(10), '') || excluded.task""",
            (thread_id, default_workdir, text),
        )

    def clear_task(self, thread_id):
        self._write("UPDATE topics SET task = NULL WHERE thread_id = ?", (thread_id,))

    def forget(self, thread_id):
        self._write("DELETE FROM topics WHERE thread_id = ?", (thread_id,))

    def get_meta(self, key):
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key, value):
        self._write("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def set_last_ts(self, thread_id, last_ts):
        self._write("UPDATE topics SET last_ts = ? WHERE thread_id = ?", (last_ts, thread_id))

    def _one(self, where, params):
        row = self.db.execute(
            f"SELECT {COLUMNS} FROM topics WHERE {where}",
            params,
        ).fetchone()
        return Topic(*row) if row else None

    def get(self, thread_id):
        return self._one("thread_id = ?", (thread_id,))

    def by_conversation(self, conversation_id):
        return self._one("conversation_id = ?", (conversation_id,))

    def bound(self):
        rows = self.db.execute(
            f"SELECT {COLUMNS} FROM topics WHERE conversation_id IS NOT NULL ORDER BY thread_id"
        ).fetchall()
        return [Topic(*row) for row in rows]

    def add_question(self, thread_id, conversation_id, request_id, message, groups):
        cursor = self.db.execute(
            """INSERT INTO questions (thread_id, conversation_id, request_id, message, groups, messages)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (thread_id, conversation_id, request_id, message, json.dumps(groups), json.dumps([None] * len(groups))),
        )
        self.db.commit()
        return cursor.lastrowid

    def _question(self, where, params):
        row = self.db.execute(f"SELECT {QUESTION_COLUMNS} FROM questions WHERE {where}", params).fetchone()
        if not row:
            return None
        question = Question(*row)
        for name in JSON_FIELDS:
            setattr(question, name, json.loads(getattr(question, name)))
        return question

    def get_question(self, qid):
        return self._question("id = ?", (qid,))

    def question_by_request(self, request_id):
        return self._question("request_id = ?", (request_id,))

    def question_by_message(self, thread_id, message_id):
        """(question id, group index) of the question message replied to, or None."""
        rows = self.db.execute(
            "SELECT id, messages FROM questions WHERE thread_id = ? AND status = 'open'", (thread_id,)
        ).fetchall()
        for qid, messages in rows:
            messages = json.loads(messages)
            if message_id in messages:
                return qid, messages.index(message_id)
        return None

    def set_question_message(self, qid, index, message_id):
        messages = self.get_question(qid).messages
        messages[index] = message_id
        self.update_question(qid, messages=messages)

    def update_question(self, qid, **fields):
        values = {name: json.dumps(value) if name in JSON_FIELDS else value for name, value in fields.items()}
        assignments = ", ".join(f"{name} = ?" for name in values)
        self._write(f"UPDATE questions SET {assignments} WHERE id = ?", (*values.values(), qid))
