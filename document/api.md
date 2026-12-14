# Held AI Agent API

As of 2026-12-10.

The Held AI Agent API answers chat messages with a four-agent Gemini pipeline and saves each conversation in the Held app's own PostgreSQL tables (`ChatSession`, `ChatMessage`). Replies can draw on the app's Library and cite its lessons (see [The Held Library in replies](#the-held-library-in-replies)).

## Base URLs

| Environment | URL |
| :--- | :--- |
| Used by the app | `https://agentapi.devvibe.com` |
| Render | `https://held-ai.onrender.com` (no database since the testing Supabase was removed, 2026-12-02) |
| Local | `http://127.0.0.1:8000` (or the port you start it on) |

Swagger is served at `/docs` only when `SHOW_API_DOCS=true`, for local testing. It is off on Render.

## Endpoints

| Method | Endpoint | Purpose | Token |
| :--- | :--- | :--- | :--- |
| `POST` | `/agentic/stream` | Send a message; the reply comes as server-sent events | Yes |
| `POST` | `/agentic/run` | Send a message; the reply comes as JSON | Yes |
| `GET` | `/agentic/health` | Service and database check | No |
| `GET` | `/` | Liveness check; touches no database | No |

There are no other endpoints. User, disease, admin, document, grief-note and session endpoints were removed: grief notes are read by the agent's own tools during a chat (see [Grief notes in chat](#grief-notes-in-chat)).

## Authentication

Every endpoint except `/` and `/agentic/health` needs a Held access token:

```http
Authorization: Bearer <held_access_token>
```

- **Verification:** a token signed with the server's `JWT_SECRET` is verified locally, with no call to Held. A token signed with another key is accepted only if Held confirms it through `GET {HELD_API_BASE_URL}/auth/me`; a confirmation is reused for 60 seconds.
- **User:** the token's `sub` must be the `id` of a row in the Held `User` table. This service never creates users.
- **Ownership:** a user sees only their own chats. A `user_id` sent in the body is ignored. A user whose `User.role` is `ADMIN` can open any chat.
- **Expiry:** Held access tokens last 15 minutes. Get a new one from Held's login or refresh.

| Status | `detail.code` | Meaning |
| :--- | :--- | :--- |
| `401` | `TOKEN_MISSING` | No `Authorization: Bearer` header |
| `401` | `TOKEN_INVALID` | Malformed, tampered, or not confirmed by Held |
| `401` | `TOKEN_EXPIRED` | The token has expired |
| `401` | `USER_NOT_FOUND` | The token's user is not in the `User` table |
| `503` | (text) | The token could not be checked: `JWT_SECRET` does not match and Held could not be reached |

## Sending a message

`POST /agentic/run` and `POST /agentic/stream` take the same body.

```json
{
  "prompt": "I feel overwhelmed and need help taking one small step.",
  "session_id": "6f0c7c8e-1c2d-4c1e-9a55-0f6a1d2b3c4d"
}
```

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `prompt` | string | Yes | 1 to 10,000 characters, trimmed |
| `session_id` | string | No | The chat to continue. Leave it out to start a new chat |
| `isNote` | boolean | No | Default `false`. `true` when `prompt` is a grief note the user wrote in the app (see below) |
| `griefNoteId` | string | No | The note's id (`GriefNote.id`), only with `isNote: true`. Binds the new chat to the note |
| `metadata` | object | No | Custom data stored on a new chat. The `memory` key is reserved and dropped |
| `title` | string | No | Ignored: the AI names each new chat |
| `user_id` | string | No | Ignored: the user comes from the token |
| `session`, `session_data` | object | No | Older nested form; `id` and `metadata` inside are read as above |

Any other field is rejected with `422`. A `422` says which field is wrong and why, but never repeats what was sent, because a prompt can hold a sensitive disclosure.

### A grief note sent from the app (`isNote`)

With `"isNote": true` the agent replies to the note as a grief companion.

- Each note starts its own new chat; a `session_id` is ignored.
- **One chat per note:** with `griefNoteId`, the chat is bound to the note (`session.grief_note_id`). Sending the same note again returns `409` with `detail: {"code": "NOTE_CHAT_EXISTS", "session_id": "..."}` and writes no reply: open that chat instead. A note that is not the user's returns `404` `NOTE_NOT_FOUND`. If a note's first reply fails, its chat is discarded, so the note can be sent again.
- The chat and the note's message are marked `"isNote": true` in their `metadata`.
- Crisis language in the note still gets a crisis reply.
- Follow-up messages in that chat are sent without `isNote`, with the chat's `session_id`.
- The note's mood reaches the agent only if the app writes it into `prompt`, for example `Mood: Sad`.

### `POST /agentic/run`

```json
{
  "response": "A week like that leaves very little room to breathe...",
  "session_id": "6f0c7c8e-1c2d-4c1e-9a55-0f6a1d2b3c4d",
  "session": {
    "id": "6f0c7c8e-1c2d-4c1e-9a55-0f6a1d2b3c4d",
    "user_id": "usr_...",
    "title": "Stressful week at work",
    "status": "ACTIVE",
    "metadata": {},
    "session_summary": null,
    "last_summarized_message_id": null,
    "total_message_count": 2,
    "created_at": "2026-11-19T10:00:00.123000+00:00",
    "updated_at": "2026-11-19T10:00:05.456000+00:00"
  },
  "sources": []
}
```

`sources` lists the Library lessons the reply cites, and is `[]` when it cites none (see [The Held Library in replies](#the-held-library-in-replies)). Times are UTC, in ISO 8601 with a `+00:00` offset. The reply is Markdown: short paragraphs, `**bold**` questions and labels, `-` bullets and `1.` steps. When `SHOW_TOKEN_USAGE=true` the response also has `usage` (the reply's token counts and estimated cost); it is off by default.

### `POST /agentic/stream`

The reply is reviewed in full before any text is sent, then streamed in small parts as `text/event-stream`. Each event is one `data:` line of JSON.

```text
data: {"sessionId": "6f0c...", "session_id": "6f0c...", "session": {...}}

data: {"text": "A week like that leaves "}

data: {"text": "very little room to breathe..."}

data: {"done": true, "sessionId": "6f0c...", "session_id": "6f0c...", "session": {...}, "sources": []}
```

1. **First event:** the chat's ID, before any text. For a new chat the title is a placeholder.
2. **`text` events:** the reply, in order. Join them to get the full text.
3. **`done` event:** the chat with its AI-written title, the reply's `sources` (the Library lessons it cites, often `[]`), and `usage` when `SHOW_TOKEN_USAGE=true`.

**Error event.** When no reply can be written, for example during a Gemini rate limit or outage, there are no `text` events. One error event is sent instead and the stream ends:

```text
data: {"detail": "The AI is getting too many requests right now. Please try again in about 39 seconds.", "status": 429, "retry_after": 39, "session_discarded": true}
```

| Field | Meaning |
| :--- | :--- |
| `status` | `429` rate limit, `503` AI unavailable, `504` timed out |
| `detail` | A message that can be shown to the user |
| `retry_after` | Seconds to wait, on a rate limit |
| `session_discarded` | `true` when the new chat was not kept; retry without `session_id` |

The app should treat any event with `status` as an error: show `detail`, offer Retry, and keep the user's text. A message that may show risk (thoughts of dying, self-harm, an overdose) never gets this event: when the AI is unavailable it gets a fixed crisis reply with 988 and 911 instead.

## Chat list and history

The app lists chats, shows a chat's messages, and archives or deletes chats through Held's own API (`/chat-sessions`), which reads the same `ChatSession` and `ChatMessage` rows. This service only answers messages.

- **Continuing a chat:** send its `session_id` with the next message to `/agentic/run` or `/agentic/stream`.
- **Message metadata:** a grief note's message has `"isNote": true`, and a reply has its token use under `usage` and, when it cites the Library, its `sources` (as in the response), so the app can show the lesson cards again when it reloads a chat. Held's API returns this `metadata` as stored, so the token use reaches the app there whatever `SHOW_TOKEN_USAGE` says.
- **The chat's own `metadata`** holds this service's hidden memory; Held's API does not return it.

## Health

| Endpoint | Response |
| :--- | :--- |
| `GET /` | `{"status": "ok", "app_name": "Held AI Agent API"}` |
| `GET /agentic/health` | `{"status": "ok", "app_name": "...", "database": {"connected": true}, "library": {"loaded": true}}`. Always `200`; when the database does not answer within 5 seconds, `status` is `degraded` and `connected` is `false`. `library.loaded` is `false` until the first chat message after a restart has loaded the Library |

## Errors

| Code | When |
| :--- | :--- |
| `401` | Token missing, invalid or expired, or the user is not in `User` (see [Authentication](#authentication)) |
| `404` | The `session_id` sent is not one of the user's chats, or the `griefNoteId` is not the user's note (`NOTE_NOT_FOUND`) |
| `409` | The grief note already has a chat (`NOTE_CHAT_EXISTS`, with its `session_id`) |
| `422` | Invalid body: empty or over 10,000 characters, an unknown field, or `griefNoteId` without `isNote`. The sent values are not echoed |
| `429` | Gemini rate limit; the `Retry-After` header gives the wait (on the stream: the error event) |
| `503` | The AI or the database is unavailable, or the token could not be checked |
| `504` | The reply took longer than the time limit (240 seconds) |

## Grief notes in chat

The writer agent can read the user's own grief notes during a chat, with three read-only tools: `recent_notes`, `note_by_date` and `mood_summary`. They are bound to the token's user and take no user ID, so no one can read another user's notes. The app does not call them; the agent decides when a question needs the notes, for example "how has my last month been?".

## The Held Library in replies

The Held app's Library (its educational collections and lessons) is part of the agent's knowledge. For a message such as "I'm feeling depressed. What can I do to feel better quickly?", the writer searches the Library, writes one reply that combines the matching lessons with its own knowledge, and cites the lessons it used.

- **When it is used:** the router names the Library topics that fit the message, chosen from the Library's own conditions (Depression, Insomnia, Panic Disorder and so on). Only then does the writer search, within those topics: the search always runs, with the words the writer chooses. Greetings, thanks, small talk and messages that only share a moment get no search. A crisis, an off-topic message, a message that may show risk and a grief note sent from the app never use the Library.
- **Search:** published lessons only, by meaning and by keywords; the best 3 that are relevant enough. With two topics ("what is depression and bipolar disorder?"), each topic is ranked on its own and gets its best 2, the user's own conditions first.
- **Citations:** the writer marks each lesson it uses with its number, such as `[1]`. The auditor checks each mark against the lessons found, and code keeps only lessons the search returned, at most 5. Those lessons become `sources`, and the marks are then removed from the text, so the user sees clean text and the lesson cards. With `LIBRARY_SOURCES_IN_REPLY=true` the reply also ends with a list of the lessons:

```text
Picking one small task, like a shower or a short walk, can be enough for today.

**From the Held Library**

- Making a low-energy day more manageable (Understanding depression)
```

- **`sources`:** the same lessons, for cards in the app (in the `/run` response, the stream's `done` event, and the reply's message `metadata`):

```json
"sources": [
  {
    "ref": 1,
    "lessonId": "6d1f...",
    "collectionId": "a2c4...",
    "title": "Making a low-energy day more manageable",
    "collectionTitle": "Understanding depression",
    "type": "ARTICLE"
  }
]
```

| Field | Meaning |
| :--- | :--- |
| `ref` | 1, 2, 3... in the order the reply used the lessons (the `[1]` marks in the text, when `LIBRARY_CITATION_MARKERS=true`) |
| `lessonId`, `collectionId` | The lesson and its collection: open it with Held's `GET /collections/{collectionId}` |
| `title`, `collectionTitle` | For the card |
| `type` | `ARTICLE` or `VIDEO` |

The app shows `sources` as lesson cards, so set `LIBRARY_SOURCES_IN_REPLY=false` on the server: the list is then not also at the end of the text.

**Where the Library comes from.** The agent reads it from Held's `GET /collections` with the user's own access token (every user sees the same published Library; nothing about the user is kept). It is loaded by the first chat message after a restart, kept in memory, and refreshed every 15 minutes in the background. When Held cannot be reached, replies are written without it.

## Memory

- **Within a chat:** the latest 20 messages, plus a rolling summary of older ones, updated in the background every 10 messages.
- **New chat:** starts fresh. Earlier chats are searched only when the user refers back to one ("last time I told you about my manager").
- **Everything comes from the token's user.** One user's chats and memory never reach another user.

More detail: [context.md](./context.md). Tables: [scheme.md](./scheme.md).

## Server settings

| Setting | Use |
| :--- | :--- |
| `DATABASE_URL` | The Held PostgreSQL database |
| `GEMINI_API_KEY` | Gemini key; use a paid key in production |
| `JWT_SECRET` | The key Held signs access tokens with |
| `HELD_API_BASE_URL` | Held API, to confirm a token signed with another key and as the profile fallback. Can be empty when `JWT_SECRET` is set |
| `SUPPORT_COUNTRY` | Country of the crisis lines replies give. Default `US` |
| `LIBRARY_API_URL` | The Held API the Library is read from. Default `https://heldapi.devvibe.com/api`; empty turns the Library off |
| `LIBRARY_SOURCES_IN_REPLY` | `true` lists the cited lessons at the end of the reply. Default `true`; set `false`, since the app shows `sources` as cards |
| `LIBRARY_CITATION_MARKERS` | `true` keeps the `[1]` marks in the reply text. Default `false`: the marks only pick the lessons for the cards |
| `GEMINI_EMBEDDING_MODEL` | Model for searching the Library by meaning. Default `gemini-embedding-001` |
| `SHOW_TOKEN_USAGE` | `true` shows token use to the app. Default `false` |
| `SHOW_API_DOCS` | `true` serves Swagger at `/docs`. Default `false` |
