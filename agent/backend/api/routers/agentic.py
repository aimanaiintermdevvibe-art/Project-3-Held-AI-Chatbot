import asyncio
import json
import logging
import re
from dataclasses import dataclass, field

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from fastapi import Depends

from backend.ai_wrapper.client import GeminiClient, ProviderBusyError
from backend.ai_wrapper.memory import (
    asks_about_safety,
    newest_concern_to_raise,
    RECENT_MESSAGES,
    build_context,
    build_user_memory,
    generate_title,
    refresh_summary,
    summary_due,
    unsummarized,
)
from backend.ai_wrapper.orchestrator import AgenticPipeline
from backend.ai_wrapper.usage import UsageTracker, log_usage, track_usage
from backend.core.config import get_settings
from backend.core.auth import AccessTokenPayload, fetch_user_profile, require_auth
from backend.schemas.agentic import AgenticRunRequest, AgenticRunResponse
from backend.db import repository
from backend.grief.note_tools import NoteTools
from backend.library.catalog import LibraryStore
from backend.library.tools import LibraryLookup
from backend.tools.user_profile import UserProfileTool, mode_fields

logger = logging.getLogger("held_ai.agentic")

# Generation requires a signed-in user that exists in the Held "User" table: every turn
# is stored in "ChatSession" / "ChatMessage" and remembered on later turns. The app reads its chat
# list and history from Held's own API, so this service serves only the chat itself.
router = APIRouter(prefix="/agentic")
settings = get_settings()
gemini_client = GeminiClient(settings)
pipeline = AgenticPipeline(gemini_client, settings)
# The Held Library, read through the Held API with the signed-in user's token and kept in memory.
library_store = LibraryStore(
    settings.library_api_url,
    embed=lambda texts, task_type: gemini_client.embed(texts, task_type=task_type),
)
HEALTH_DB_TIMEOUT_SECONDS = 5.0

# ---------------------------------------------------------------------------
# Background queue
#
# After a turn is saved, the rolling summary (when one is due) and, for a new
# chat, the user memory are updated here, so the user never waits for those
# model calls. A single long-running consumer task drains the queue one job at
# a time, which also keeps two summaries of one chat from racing.
# ---------------------------------------------------------------------------
_summary_queue: asyncio.Queue | None = None
_consumer_task: asyncio.Task | None = None


async def _summary_consumer(queue: asyncio.Queue) -> None:
    """Long-running task that drains the background queue.

    Each item is a coroutine factory (zero-arg async callable).  Running them
    serially keeps DB write pressure low and avoids concurrent summary races on
    the same session.
    """
    while True:
        job = await queue.get()
        try:
            await job()
        except Exception as exc:
            logger.warning("Background summary job failed: %s", exc)
        finally:
            queue.task_done()


def _ensure_consumer() -> asyncio.Queue:
    """Start (or restart, on a new event loop) the consumer and return its queue."""
    global _summary_queue, _consumer_task
    loop = asyncio.get_running_loop()
    queue = _summary_queue
    if (queue is None or _consumer_task is None or _consumer_task.done()
            or _consumer_task.get_loop() is not loop):
        queue = _summary_queue = asyncio.Queue()
        _consumer_task = loop.create_task(_summary_consumer(queue), name="summary_consumer")
    return queue


def _enqueue(job) -> None:
    _ensure_consumer().put_nowait(job)


def _summary_job(session_id: str, known: list[dict]):
    """Fold the chat's unsummarized messages into its rolling summary. known are the messages
    the turn already had (the latest ones, with the two it saved), so the job reads only the
    session row, to see whether another job summarized meanwhile, and reads messages only when
    the summary has fallen further behind than known reaches."""

    async def job() -> None:
        tracker = UsageTracker()
        with track_usage(tracker):
            session = await repository.get_chat_session(session_id)
            if not session:
                return
            anchor = session.get("last_summarized_message_id")
            pending = unsummarized(session, known)
            if pending is None:
                pending = await repository.get_messages_after(session_id, anchor)
            state = await refresh_summary(gemini_client, settings, session, pending)
        log_usage("summary", tracker, session=session_id)
        if state:
            await repository.save_session_summary(session_id, previous_anchor=anchor, **state)

    return job


def _user_memory_job(user_id: str, previous: list[dict]):
    """Rebuild the user memory from the recaps a new chat's first reply already loaded."""

    async def job() -> None:
        tracker = UsageTracker()
        with track_usage(tracker):
            summary = await build_user_memory(gemini_client, settings, previous)
        log_usage("user_memory", tracker, user=user_id)
        if summary:
            await repository.save_user_memory(user_id, summary)

    return job


@router.get("/health", tags=["Health"], summary="Agent API & DB Health")
async def health_check():
    # Public: reports no row counts or user data, and an unreachable
    # database must not hold the request for the pool's 60 s connect timeout.
    try:
        async with asyncio.timeout(HEALTH_DB_TIMEOUT_SECONDS):
            connected = await repository.ping_database()
    except Exception as exc:
        logger.warning("Health check could not reach the database: %r", exc)
        connected = False
    return {
        "status": "ok" if connected else "degraded",
        "app_name": settings.app_name,
        "database": {"connected": connected},
        "library": {"loaded": library_store.library is not None},
    }


def _extract_session_params(payload: AgenticRunRequest) -> tuple[str | None, str | None, dict | None]:
    nested = payload.session or payload.session_data or {}
    session_id = payload.session_id or nested.get("id") or nested.get("session_id")
    title = payload.title or nested.get("title")
    metadata = payload.metadata or nested.get("metadata")
    return (
        str(session_id).strip() if session_id else None,
        str(title).strip() if title else None,
        metadata if isinstance(metadata, dict) else None,
    )


@dataclass
class _Chat:
    session: dict
    history: list[dict]  # this chat's latest stored messages (at most RECENT_MESSAGES), oldest first
    memory: dict | None
    is_new: bool
    previous: list[dict] = field(default_factory=list)  # recaps of other chats, for a new chat only
    profile: dict | None = None  # the user's mode fields, kept with the chat (read once per chat)


async def _find_note_chat(user_id: str, note_id: str) -> dict | None:
    """The user's grief note and its chat (see repository.find_note_chat); 503 when the database
    cannot say."""
    try:
        return await repository.find_note_chat(user_id, note_id)
    except Exception as exc:
        logger.warning("Could not look up the chat for note %s: %s", note_id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not start a conversation. Please try again.",
        ) from exc


def _note_chat_exists(session_id: str) -> HTTPException:
    """409 for a note that already has a chat: the app opens session_id instead."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": "NOTE_CHAT_EXISTS", "message": "This note already has a chat.", "session_id": session_id},
    )


async def _open_conversation(payload: AgenticRunRequest, principal: AccessTokenPayload) -> _Chat:
    """An existing chat: the session, its latest messages and the user memory, in one read.
    A new chat: the session is created, and recaps of the user's other recent chats are read."""
    req_session_id, _, meta_param = _extract_session_params(payload)
    note_id = payload.griefNoteId
    if payload.isNote:  # a grief note sent from the app starts its own chat
        req_session_id = None
        meta_param = {**(meta_param or {}), "isNote": True}
    if note_id:  # one chat per note: an existing one is not answered again
        found = await _find_note_chat(principal["user_id"], note_id)
        if found is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "NOTE_NOT_FOUND", "message": "Grief note not found."},
            )
        if found["session_id"]:
            raise _note_chat_exists(found["session_id"])
    owner_id = None if principal["role"] == "ADMIN" else principal["user_id"]
    if req_session_id:
        opened = await repository.open_chat(req_session_id, user_id=owner_id, recent=RECENT_MESSAGES)
        if not opened:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat session not found.")
        session, history, earlier, profile = opened
        return _Chat(session, history, build_context(history, session, earlier=earlier), is_new=False,
                     profile=profile)

    excerpt = payload.prompt[:40].strip() + ("..." if len(payload.prompt) > 40 else "")
    session = await repository.create_chat_session(
        user_id=principal["user_id"], title=excerpt or "New Conversation",
        metadata=_client_metadata(meta_param), grief_note_id=note_id,
    )
    if not session and note_id:  # another request for the same note created its chat first
        found = await _find_note_chat(principal["user_id"], note_id)
        if found and found["session_id"]:
            raise _note_chat_exists(found["session_id"])
    if not session:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not start a conversation. Please try again.",
        )
    previous, earlier = await asyncio.gather(_previous_conversations(session), _user_memory(session["user_id"]))
    return _Chat(
        session, [], build_context([], session, previous=previous, earlier=earlier), is_new=True, previous=previous,
    )


_NOTE_RESPONSES: dict = {
    404: {"description": "griefNoteId is not one of the user's notes (`NOTE_NOT_FOUND`)."},
    409: {"description": "The note already has a chat (`NOTE_CHAT_EXISTS`). `detail.session_id` is "
                         "that chat: open it instead of sending the note again."},
}


@router.post(
    "/run", response_model=AgenticRunResponse, response_model_exclude_none=True,
    dependencies=[Depends(require_auth)], responses=_NOTE_RESPONSES,
)
async def run_agentic(payload: AgenticRunRequest, request: Request) -> AgenticRunResponse:
    principal: AccessTokenPayload = request.state.user
    chat = await _open_conversation(payload, principal)
    session = chat.session
    tracker = UsageTracker()
    try:
        profile = await _chat_profile(chat, request, principal)
        library = await _library_for(request, profile)
        async with asyncio.timeout(settings.agentic_run_timeout_seconds):
            with track_usage(tracker):
                response = await pipeline.run(
                    prompt=payload.prompt, memory=chat.memory, profile=profile,
                    recall=_recall_for(chat), note_tools=NoteTools(principal["user_id"]), is_note=payload.isNote,
                    library=library,
                )
    except Exception as exc:
        log_usage("failed_turn", tracker, session=session["id"])
        await _discard_if_new(session, chat.is_new)
        status_code, detail, headers = _failure(exc)
        raise HTTPException(status_code=status_code, detail=detail, headers=headers) from exc

    sources = library.sources if library else []
    usage = await _finish_turn(chat, payload.prompt, response, tracker, is_note=payload.isNote, sources=sources)
    return AgenticRunResponse(
        response=response, session_id=session["id"], session=session, sources=sources,
        usage=usage if settings.show_token_usage else None,
    )


@router.post("/stream", dependencies=[Depends(require_auth)], responses=_NOTE_RESPONSES)
async def stream_agentic(payload: AgenticRunRequest, request: Request) -> StreamingResponse:
    principal: AccessTokenPayload = request.state.user
    chat = await _open_conversation(payload, principal)
    session, is_new = chat.session, chat.is_new
    tracker = UsageTracker()

    async def events():
        # 1. The client gets the session ID before any answer text.
        yield _sse({"sessionId": session["id"], "session_id": session["id"], "session": session})

        try:
            profile = await _chat_profile(chat, request, principal)
            library = await _library_for(request, profile)
            async with asyncio.timeout(settings.agentic_run_timeout_seconds):
                # Keep the complete answer behind the existing safety audit before
                # sending any user-visible text to the client.
                with track_usage(tracker):
                    response = await pipeline.run(
                        prompt=payload.prompt, memory=chat.memory, profile=profile,
                        recall=_recall_for(chat), note_tools=NoteTools(principal["user_id"]), is_note=payload.isNote,
                        library=library,
                    )
        except Exception as exc:
            log_usage("failed_turn", tracker, session=session["id"])
            await _discard_if_new(session, is_new)
            status_code, detail, headers = _failure(exc)
            event: dict[str, object] = {"detail": detail, "status": status_code}
            if headers:
                event["retry_after"] = int(headers["Retry-After"])
            if is_new:
                event["session_discarded"] = True
            yield _sse(event)
            return

        chunks = _chunk_text(response, settings.agentic_stream_chunk_size)
        for chunk in chunks:
            yield _sse({"text": chunk})
            if settings.agentic_stream_delay_seconds > 0:
                await asyncio.sleep(settings.agentic_stream_delay_seconds)

        # 2. Persist the turn and queue the background memory updates (non-blocking).
        sources = library.sources if library else []
        usage = await _finish_turn(chat, payload.prompt, response, tracker, is_note=payload.isNote, sources=sources)
        done: dict[str, object] = {
            "done": True, "sessionId": session["id"], "session_id": session["id"], "session": session,
            "sources": sources,
        }
        if settings.show_token_usage:
            done["usage"] = usage
        yield _sse(done)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _chat_profile(chat: "_Chat", request: Request, principal: AccessTokenPayload) -> dict:
    """The user's mode fields (role, relation, conditions) for this chat. Read once, through the
    profile tool, when the chat starts (or the first time an older chat without one is used),
    kept with the chat and reused by its later messages; a new chat reads it afresh. Held's
    GET /auth/me (which authentication may already have called) is the fallback."""
    if chat.profile is not None:
        return chat.profile
    profile = await UserProfileTool(principal["user_id"]).run()
    if profile is None:  # the database could not give it
        held = getattr(request.state, "held_profile", None)
        if held is None:
            held = await fetch_user_profile(request.state.access_token, principal["user_id"])
        profile = mode_fields(held)
    if profile:
        try:
            await repository.save_chat_profile(chat.session["id"], profile)
        except Exception as exc:
            logger.warning("Could not keep the profile with session %s: %s", chat.session["id"], exc)
    chat.profile = profile or {}
    return chat.profile


async def _library_for(request: Request, profile: dict | None) -> LibraryLookup | None:
    """The Held Library for this message, or None when it is off or unavailable. The user's
    conditions (from the profile) make their lessons rank a little higher."""
    library = await library_store.get(getattr(request.state, "access_token", None))
    if library is None:
        return None
    conditions = [d.get("name") for d in (profile or {}).get("diseases") or [] if isinstance(d, dict)]
    return LibraryLookup(library, conditions, sources_in_reply=settings.library_sources_in_reply,
                         show_markers=settings.library_citation_markers)


async def _user_memory(user_id: str) -> str | None:
    """The user memory, background for a new chat's first reply."""
    try:
        return await repository.get_user_memory(user_id)
    except Exception as exc:
        logger.warning("Could not load the user memory: %s", exc)
        return None


def _recall_for(chat: "_Chat"):
    """Search the user's other chats, for a message that refers back to one."""

    async def recall(query: str) -> list[dict]:
        try:
            return await repository.search_past_conversations(
                chat.session["user_id"], query, exclude_session_id=chat.session["id"],
            )
        except Exception as exc:
            logger.warning("Could not search earlier chats: %s", exc)
            return []

    return recall


async def _previous_conversations(session: dict) -> list[dict]:
    """Recaps of the user's other recent conversations, for a new chat's first reply."""
    try:
        return await repository.get_previous_conversations(
            session["user_id"], exclude_session_id=session["id"],
        )
    except Exception as exc:
        logger.warning("Could not load previous conversations: %s", exc)
        return []


def _failure(exc: Exception) -> tuple[int, str, dict[str, str] | None]:
    """Map a generation failure to (status, user-facing message, headers)."""
    if isinstance(exc, ProviderBusyError):
        wait = exc.retry_after or 60
        return (
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"The AI is getting too many requests right now. Please try again in about {wait} seconds.",
            {"Retry-After": str(wait)},
        )
    if isinstance(exc, TimeoutError):
        return status.HTTP_504_GATEWAY_TIMEOUT, "Agent response timed out.", None
    if isinstance(exc, (RuntimeError, ValueError)):
        return status.HTTP_503_SERVICE_UNAVAILABLE, "Agent service is unavailable.", None
    raise exc


async def _discard_if_new(session: dict, is_new: bool) -> None:
    """A brand-new chat whose first answer failed holds no messages; don't leave it behind."""
    if not is_new:
        return
    try:
        await repository.delete_chat_session(session["id"])
    except Exception as exc:
        logger.warning("Could not discard empty session %s: %s", session["id"], exc)


def _client_metadata(metadata: dict | None) -> dict | None:
    """Client metadata may not overwrite server-owned keys."""
    return {k: v for k, v in metadata.items() if k != "memory"} if metadata else metadata


async def _finish_turn(
    chat: _Chat, prompt: str, response: str, tracker: UsageTracker, is_note: bool = False,
    sources: list[dict] | None = None,
) -> dict:
    """Save the turn in one write (with a new chat's AI-written title, and the reply's token use
    and the Library lessons it cites in its metadata), log the token use, then
    queue the memory updates that are due: the rolling summary every SUMMARY_THRESHOLD
    messages, and the user memory when a chat starts.

    Saving is awaited, so the turn is stored before the response completes; the memory
    updates run in the background so the user never waits. Returns the turn's token use.
    """
    session = chat.session
    title = None
    if chat.is_new:
        with track_usage(tracker):
            title = await generate_title(gemini_client, settings, prompt, response)
    usage = tracker.summary()
    log_usage("turn", tracker, session=session["id"])
    try:
        saved = await repository.save_turn(
            session["id"], prompt, response, title=title,
            reply_metadata={"usage": usage, **({"sources": sources} if sources else {})},
            prompt_metadata={"isNote": True} if is_note else None,
        )
    except Exception as exc:
        logger.error("Could not persist turn for session %s: %s", session["id"], exc)
        return usage
    if not saved:
        return usage
    session.update(
        total_message_count=saved["total_message_count"], title=saved["title"], updated_at=saved["updated_at"],
    )
    if chat.is_new and chat.previous:
        await _remember_check_in(session["id"], chat.previous, response)
    known = chat.history + saved["messages"]
    if summary_due(session, known):
        _enqueue(_summary_job(session["id"], known))
    if chat.is_new and chat.previous:
        _enqueue(_user_memory_job(session["user_id"], chat.previous))
    return usage


async def _remember_check_in(session_id: str, previous: list[dict], response: str) -> None:
    """When a new chat's first reply checks in about an earlier concern, store how far that
    covers, so the user's later chats do not raise the same concern again (a new one still is)."""
    until = newest_concern_to_raise(previous)
    if not until or not asks_about_safety(response):
        return
    try:
        await repository.mark_safety_check_in(session_id, until)
    except Exception as exc:
        logger.warning("Could not record the safety check-in for session %s: %s", session_id, exc)


def _chunk_text(text: str, target_size: int = 24) -> list[str]:
    """Split text into natural word-aware chunks of roughly target_size characters."""
    if not text:
        return []
    words = re.findall(r"\S+\s*|\s+", text)
    if not words:
        return [text]

    chunks: list[str] = []
    current_chunk: list[str] = []
    current_length = 0

    for word in words:
        if len(word) > target_size * 2:
            if current_chunk:
                chunks.append("".join(current_chunk))
                current_chunk = []
                current_length = 0
            for i in range(0, len(word), target_size):
                chunks.append(word[i:i + target_size])
            continue

        if current_length + len(word) > target_size and current_chunk:
            chunks.append("".join(current_chunk))
            current_chunk = [word]
            current_length = len(word)
        else:
            current_chunk.append(word)
            current_length += len(word)

    if current_chunk:
        chunks.append("".join(current_chunk))

    return chunks


def _sse(data: dict[str, object]) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
