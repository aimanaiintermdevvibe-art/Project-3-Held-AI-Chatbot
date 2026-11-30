"""How rows of the Held database become the app's dicts, and what the database does not allow."""
from datetime import datetime
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from backend.db import repository
from backend.main import app


def test_a_session_uses_the_summary_columns_and_hides_the_user_memory():
    row = {
        "id": "c1", "userId": "usr_1", "title": "Work stress", "status": "ACTIVE",
        "metadata": '{"source": "app", "memory": {"user_memory": "They have a dog."}}',
        "createdAt": datetime(2026, 11, 6, 9, 0), "updatedAt": datetime(2026, 11, 6, 9, 5),
        "sessionSummary": "Facts: ...", "lastSummarizedMessageId": "m9", "totalMessageCount": 12,
        "griefNoteId": None,
    }
    session = repository._session_dict(row)
    assert session["metadata"] == {"source": "app"}  # the user memory is never shown to clients
    assert session["session_summary"] == "Facts: ..." and session["last_summarized_message_id"] == "m9"
    assert session["created_at"] == "2026-11-06T09:00:00+00:00"  # stored in UTC
    assert session["total_message_count"] == 12 and session["user_id"] == "usr_1"
    empty = repository._session_dict({**row, "metadata": None, "sessionSummary": None, "lastSummarizedMessageId": None})
    assert empty["metadata"] == {} and empty["session_summary"] is None
    assert session["grief_note_id"] is None
    assert repository._session_dict({**row, "griefNoteId": "note_1"})["grief_note_id"] == "note_1"


def test_the_app_ids_are_plain_text():
    assert repository._key(" cm0abc123 ") == "cm0abc123"
    assert repository._key("") is None and repository._key(None) is None and repository._key("x" * 65) is None


def test_a_failed_new_chat_is_reported_even_where_it_cannot_be_deleted(monkeypatch, fake_repo, auth):
    """A new chat whose first reply fails is deleted again; if the database refuses the delete,
    the user still gets the error, not a crash."""
    from backend.api.routers import agentic

    monkeypatch.setattr(repository, "delete_chat_session",
                        AsyncMock(side_effect=PermissionError("Chats cannot be deleted on this database.")))
    monkeypatch.setattr(agentic.pipeline, "run", AsyncMock(side_effect=RuntimeError("AI down")))
    with TestClient(app, headers=auth("usr_1")) as client:
        res = client.post("/agentic/run", json={"prompt": "Hello"})
    assert res.status_code == 503


class _Conn:
    """Records the statement a repository call sends, and answers with row."""

    def __init__(self, row):
        self.row, self.sql, self.args = row, None, None

    async def fetchrow(self, sql, *args):
        self.sql, self.args = sql, args
        return self.row


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        pool = self

        class _Ctx:
            async def __aenter__(self):
                return pool.conn

            async def __aexit__(self, *_):
                return False

        return _Ctx()


def _use(monkeypatch, row):
    conn = _Conn(row)
    monkeypatch.setattr(repository, "get_db_pool", AsyncMock(return_value=_Pool(conn)))
    return conn


def test_a_note_chat_is_created_only_for_the_users_own_note_and_only_once(monkeypatch):
    import asyncio

    conn = _use(monkeypatch, None)  # the note is someone else's, or already has a chat
    assert asyncio.run(repository.create_chat_session("usr_1", metadata={"isNote": True}, grief_note_id="note_1")) is None
    sql = " ".join(conn.sql.split())
    assert 'g.id = $5 AND g."userId" = u.id' in sql  # the note must be the user's
    assert 'ON CONFLICT ("griefNoteId") DO NOTHING' in sql  # one chat per note, even for two requests at once
    assert conn.args[4] == "note_1" and conn.args[3] == "usr_1"

    plain = _use(monkeypatch, None)
    asyncio.run(repository.create_chat_session("usr_1"))
    assert plain.args[4] is None  # an ordinary chat has no note


def test_finding_a_notes_chat(monkeypatch):
    import asyncio

    conn = _use(monkeypatch, {"id": "note_1", "session_id": "chat_9"})
    assert asyncio.run(repository.find_note_chat("usr_1", "note_1")) == {"session_id": "chat_9"}
    assert 'g."userId" = $2' in conn.sql and conn.args == ("note_1", "usr_1")
    _use(monkeypatch, {"id": "note_1", "session_id": None})
    assert asyncio.run(repository.find_note_chat("usr_1", "note_1")) == {"session_id": None}
    _use(monkeypatch, None)
    assert asyncio.run(repository.find_note_chat("usr_1", "note_1")) is None  # not found, or not the user's
