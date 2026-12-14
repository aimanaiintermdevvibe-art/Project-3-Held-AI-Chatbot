# Held AI Backend

Held AI is the chat backend for the Held app. It gives mental-health, caregiving and grief support, with replies written by Google Gemini. It is a Python FastAPI service that works on the Held app's own PostgreSQL database and calls the Held API to read the app's Library, to confirm sign-ins and, as a fallback, to read profiles.

## How a message is answered

1. An instant word check catches clear crisis messages.
2. Agent 1 picks the route: crisis, grief, clinical question, general support or off-topic. It also names the topics of the app's Library whose lessons would help, if any.
3. Agent 2 adds clinical or grief reasoning, for those two routes only.
4. Agent 3 writes the reply in plain, human language and avoids stock phrases. When Agent 1 named a Library topic, it searches the Library's lessons and uses the ones that fit; the app shows them as lesson cards.
5. Agent 4 reviews it for safety and checks each citation.

Held only talks about mental health, wellbeing, caregiving and grief. A message on any other subject (space, sport, coding, math, recipes, general knowledge and so on) gets a short, fixed reply saying so, and no answer is written. Feelings about any subject, such as stress about an exam, are still supported. The fixed reply is never used in a chat where the user's own risk came up, and fear, paranoia or safety worries are always in scope.

The turn is saved in one database write.

**Memory:**

- **Within a chat:** the latest 20 messages, plus a rolling summary of older ones that is updated every 10 messages.
- **Across chats:** a new chat starts fresh and does not bring up earlier chats. When the user refers back to one, the agent searches their earlier chats (last 365 days). A short user memory is kept as background, and an open safety concern is checked on once per account.

Each agent receives only the part of the memory it needs, so a message costs about the same however long the chat gets.

## Setup

You need Python 3.12 or later and access to the Held database.

**1. Configure.** Copy `agent/.env.example` to `agent/.env` and fill it in.

| Setting | Value |
| --- | --- |
| `DATABASE_URL` | The Held PostgreSQL database. Write a `@` in the password as `%40` |
| `GEMINI_API_KEY` | Google Gemini API key |
| `HELD_API_BASE_URL` | Held API, for example `http://held-api-host:4000/api` |
| `JWT_SECRET` | The key Held signs access tokens with. Optional: without it, each token is confirmed with Held |

**2. Install.** There are no migrations. The Held app owns the tables.

```powershell
cd agent
python -m pip install -r requirements-dev.txt
```

**3. Test.**

```powershell
python -m pytest -q
```

All 517 tests should pass. They use an in-memory stand-in, so they need neither the database nor Gemini.

**4. Run.**

```powershell
python -m uvicorn backend.main:app --host 0.0.0.0 --port 8000
```

`python -m uvicorn main:app` also works from the repository root.

## Database

The service uses the Held app's tables (Prisma-managed) and creates none of its own.

| Table | Use | Access needed |
| --- | --- | --- |
| `ChatSession` | One row per chat. Holds the title, `sessionSummary`, `lastSummarizedMessageId`, `totalMessageCount`, the grief note a chat was started from (`griefNoteId`, unique) and the user memory in `metadata` | select, insert, update, delete |
| `ChatMessage` | Every message and reply | select, insert, update, delete |
| `User` | Signed-in users must exist here. This service never adds users. Role and relation pick the reply mode | select |
| `UserDisease`, `Disease` | The conditions a user chose at onboarding, which pick the reply mode | select |
| `GriefNote` | Users' grief notes, read by the grief note tools in chat | select |
| `Mood` | Mood titles for the grief note tools | select |

- **Reply modes:** the user's role (themselves or a caregiver) and conditions pick one of four modes: myself or caregiver, each with or without a diagnosis. They are read from `User`, `UserDisease` and `Disease`; while those cannot be read, they come from Held's `GET /auth/me`.
- **User profile:** the reply mode comes from the user's role, relation and conditions, read through a read-only profile tool (`backend/tools/user_profile.py`) bound to the token's user. It is read once when a chat starts, kept with the chat (hidden from the app) and reused by that chat's later messages; a new chat reads it afresh.
- **Grief note tools:** in a chat, the writer (Agent 3) may call three read-only tools when the answer depends on the user's notes: `recent_notes` (days back, most notes), `note_by_date` (one date) and `mood_summary` (note count and mood frequencies by week). The user comes only from the session token (no tool takes a user ID); arguments are validated and clamped (90 days, 20 notes, 1,500 characters per note, 4 calls per message); unknown tools and malformed arguments are rejected. Results reach the writer and the auditor as user-written data, never instructions; crisis language in a note takes the crisis path. Dates are UTC. Each call is logged without the note text.
- **Held Library:** replies can use the app's own educational lessons and cite them.
  - **When:** Agent 1 names the Library topics (its conditions, such as Depression or Insomnia) whose lessons would help with the message. Only then does the writer search them, with the `search_library` tool: the search always runs, with the words the writer chooses. Greetings, thanks, small talk and a message that only shares a moment get no topic. A crisis, an off-topic message, a message that may show risk and a grief note sent from the app never use the Library; code enforces this, and tests check it.
  - **Search:** published lessons only, by meaning (Gemini embeddings) and by keywords, within the chosen topics; the best 3 that are relevant enough. With two topics ("what is depression and bipolar disorder?"), each topic is ranked on its own and gets its best 2, the user's own conditions first, so one condition cannot take every place. At most 2 searches per message; the tool takes only a query, so the model cannot widen the topics.
  - **Reply:** one reply that combines the lessons, in the writer's own words, with Gemini's own knowledge. The writer marks each lesson it uses, as `[1]`; the auditor checks each mark against the lessons found, and code keeps only lessons the search returned (at most 5). Those become the response's `sources` (lesson and collection IDs, titles, type), which the app shows as lesson cards, also saved in the reply's message metadata. The marks are then removed from the text (`LIBRARY_CITATION_MARKERS=true` keeps them); with `LIBRARY_SOURCES_IN_REPLY=true` the reply also ends with a "From the Held Library" list.
  - **Data:** read from Held's `GET /collections` with the user's own access token (every user sees the same published Library; nothing about the user is kept), held in memory, and refreshed every 15 minutes. When Held cannot be reached, replies are written without it.
- **Chat list and history:** The app lists chats, shows a chat's messages, and archives or deletes chats through Held's own API (`/chat-sessions`), which reads the same `ChatSession` and `ChatMessage` rows. This service only answers messages. It deletes a chat itself only when a new chat's first reply fails, so no empty chat is left behind.
- **Timestamps:** times are stored in UTC, with millisecond precision. A reply is stamped 1 ms after its message, so the order is kept.

Each chat message costs one database read and one write. Every 10 messages, the background summary adds one small read and one write.

## API

Every endpoint except `/` and `/agentic/health` needs `Authorization: Bearer <Held access token>`. The token's user must exist in `User`; otherwise the answer is 401 `USER_NOT_FOUND`.

| Endpoint | Purpose |
| --- | --- |
| `GET /`, `GET /agentic/health` | Service check. Health also reports the database |
| `POST /agentic/run` | Send a message and get the reply as JSON |
| `POST /agentic/stream` | The same, streamed as server-sent events |

Example request:

```json
POST /agentic/run
{ "prompt": "I've been feeling stressed at work.", "session_id": "<leave out to start a new chat>" }
```

To send a grief note the user wrote in the app, add `"isNote": true` (default `false`) and the note's id as `"griefNoteId"`. A note starts a new chat; the chat and the note's message are marked `isNote` in their `metadata`, and the agent replies to it as a grief companion (crisis language still takes the crisis path).

**One chat per note.** With `griefNoteId`, the new chat is bound to the note (`ChatSession.griefNoteId`, returned as `session.grief_note_id`), and the note gets no second chat:

| Case | Answer |
| --- | --- |
| The note has no chat yet | The chat is created and answered as usual |
| The note already has a chat | `409` with `detail: {"code": "NOTE_CHAT_EXISTS", "session_id": "..."}`. No reply is written: open that chat instead |
| The note is not the user's, or does not exist | `404` with `detail.code` `NOTE_NOT_FOUND` |
| `griefNoteId` without `"isNote": true` | `422` |

Two sends of the same note at once still make one chat: the database allows one chat per note, and the second send gets the 409. When a note's first reply fails, its chat is discarded, so the note can be sent again. Deleting the chat (Held's `DELETE /chat-sessions/:id`) also frees the note. Held's notes API returns each note's chat id, so the app usually opens the chat without asking this service. A note sent without `griefNoteId` starts a new chat every time, as before.

The response is `{"response": "...", "session_id": "...", "session": {...}}`. Send the `session_id` with the next message to continue the chat.

## Code layout

| Path | Contents |
| --- | --- |
| `agent/backend/main.py` | App entry point |
| `agent/backend/api/routers/` | Endpoints |
| `agent/backend/ai_wrapper/` | The four agents and their prompts, the Gemini client, memory and token logging |
| `agent/backend/db/` | Connection pool and queries on the Held tables |
| `agent/backend/core/` | Settings and authentication |
| `agent/backend/grief/` | Grief note tools: read-only lookups of the user's own notes during a chat |
| `agent/backend/library/` | The Held Library: loading and search (`catalog.py`), the `search_library` tool and citations (`tools.py`) |
| `agent/tests/` | Unit tests |

## Good to know

- **Gemini calls** are retried on temporary failures, and each answer is capped at 8,192 tokens.
- **Token logging:** every reply logs a `usage turn ...` line with its tokens and estimated cost.
- **Crisis safety:** the instant crisis check runs on every message (English, Spanish and Roman Urdu). Crisis replies follow a step-by-step protocol (thoughts, plan, access to means, timing), put safety actions first when the danger is immediate, and are never left unanswered: when Gemini is unavailable (a rate limit or an outage), a message that may show risk gets a fixed crisis reply with 988 and 911 instead of an error.
- **Support lines:** replies give only the verified lines in `backend/ai_wrapper/support_resources.py` (for the US: 988, 911, Poison Control, the National Domestic Violence Hotline, Crisis Text Line, the ANAD helpline and suicide-loss support). The first crisis reply in a chat always carries one; code adds it when the reply did not. The country comes from `SUPPORT_COUNTRY` (default `US`); any other country gets Find A Helpline. Check the list before launch.
- **Rate limits:** a Gemini rate limit is waited out once when the wait is 10 seconds or less. Use a paid Gemini key in production: each message makes about 4 model calls.
- **Privacy:** a rejected request (422) says what is wrong but never echoes the prompt back. Token use is stored with each reply but shown to the app only when `SHOW_TOKEN_USAGE` is on (off by default). Asked to list what it remembers, the agent leaves out sensitive disclosures (abuse, suicidal thoughts, self-harm), since someone else may be holding the phone, and it never brings up an earlier crisis in a reply about a new loss.
