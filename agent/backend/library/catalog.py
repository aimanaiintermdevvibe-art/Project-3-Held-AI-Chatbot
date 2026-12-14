"""The Held app's Library: the educational collections and lessons users read in the app.

Read-only, through the Held API: GET /collections returns every published collection with its
condition and its lessons. It is read with the signed-in user's own access token; every user
sees the same published Library, and nothing about the user (such as their favourites) is kept.

The Library is small (about 120 lessons of about 200 words), so it is kept in memory. It is
loaded by the first chat message after the server starts, which waits for it at most
FIRST_LOAD_WAIT_SECONDS, and then refreshed in the background every REFRESH_SECONDS, so no
message waits for a refresh. When the Held API cannot be reached, replies are written without
the Library and loading is tried again after RETRY_SECONDS.

Search is hybrid, within the topics the router chose: by meaning (Gemini embeddings of each
lesson, made in the background after a load, and of the search) and by keywords (BM25). Until
the embeddings are ready, or when a search cannot be embedded, it is by keywords alone. Lessons
are embedded in batches, and each batch is kept, so after a failure (such as a rate limit) the
next try, RETRY_SECONDS later, embeds only the rest.
"""
import asyncio
import html
import logging
import math
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger("held_ai.library")
# One line per load and per search (topics, how much was found; never the search's words),
# shown at INFO level on the console like the note tools' log.
logger.setLevel(logging.INFO)
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    logger.addHandler(_handler)
logger.propagate = False

REFRESH_SECONDS = 15 * 60
RETRY_SECONDS = 60
FIRST_LOAD_WAIT_SECONDS = 6.0
HTTP_TIMEOUT_SECONDS = 15.0
QUERY_EMBED_TIMEOUT_SECONDS = 5.0
EMBED_BATCH = 50  # lessons embedded per request; each batch is kept as soon as it is done
MAX_PAGES = 20
PAGE_SIZE = 100
MAX_TEXT_CHARS = 2500

TOP_K = 3  # lessons a search returns for one topic
PER_TOPIC = 2  # for each topic, when a search covers more than one
# Search by meaning: a lesson is a match when its similarity to the search is at least
# MIN_SIMILARITY and within RELATIVE_WINDOW of the best match on its topic. Keywords only reorder
# matches. Measured on the Library (gemini-embedding-001, 768 dimensions): matching lessons score
# about 0.65-0.79, unrelated searches 0.49-0.56.
MIN_SIMILARITY = 0.62
RELATIVE_WINDOW = 0.06
KEYWORD_WEIGHT = 0.03

Embed = Callable[[list[str], str], Awaitable[list[list[float]]]]


@dataclass(frozen=True)
class Lesson:
    id: str
    collection_id: str
    collection_title: str
    topic: str  # the collection's condition (Disease name), or the collection's title without one
    type: str  # ARTICLE or VIDEO
    title: str
    description: str
    text: str  # the article as plain text; empty for a video
    updated_at: str

    def document(self) -> str:
        """What is embedded for search by meaning."""
        return "\n".join(part for part in (
            self.title, self.description, f"{self.collection_title} ({self.topic})", self.text,
        ) if part)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

_BREAK = re.compile(r"<\s*(?:/?\s*(?:p|h[1-6]|ul|ol|blockquote|pre)|br|hr)\b[^>]*>", re.I)


def lesson_text(markup: Any) -> str:
    """An article's sanitized HTML as plain text: one line per paragraph, heading or list item.
    Inline tags (bold, links, images) keep only their text."""
    if not isinstance(markup, str) or not markup.strip():
        return ""
    text = re.sub(r"<\s*li\b[^>]*>", "\n- ", markup, flags=re.I)
    text = _BREAK.sub("\n", text)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    lines = (re.sub(r"\s+", " ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line and line != "-")[:MAX_TEXT_CHARS]


def _text(value: Any, limit: int) -> str:
    return re.sub(r"\s+", " ", value).strip()[:limit] if isinstance(value, str) else ""


def parse_lessons(collections: Iterable[Any]) -> list[Lesson]:
    """The published lessons in GET /collections' collections. Anything malformed is skipped."""
    lessons = []
    for c in collections:
        if not isinstance(c, dict) or c.get("status") != "PUBLISHED" or not c.get("id"):
            continue
        collection_title = _text(c.get("title"), 200)
        disease = c.get("disease") if isinstance(c.get("disease"), dict) else {}
        topic = _text(disease.get("name"), 120) or collection_title
        if not topic:
            continue
        for item in c.get("lessons") or []:
            if not isinstance(item, dict) or not item.get("id") or not _text(item.get("title"), 200):
                continue
            kind = item.get("type") if item.get("type") in ("ARTICLE", "VIDEO") else "ARTICLE"
            lessons.append(Lesson(
                id=str(item["id"]),
                collection_id=str(c["id"]),
                collection_title=collection_title,
                topic=topic,
                type=kind,
                title=_text(item.get("title"), 200),
                description=_text(item.get("description"), 500),
                text=lesson_text(item.get("htmlContent")) if kind == "ARTICLE" else "",
                updated_at=str(item.get("updatedAt") or ""),
            ))
    return lessons


async def fetch_collections(base_url: str, token: str) -> list[dict]:
    """Every published collection with its lessons, from the Held API, page by page."""
    found: list[dict] = []
    cursor = None
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
        for _ in range(MAX_PAGES):
            params: dict[str, Any] = {"limit": PAGE_SIZE}
            if cursor:
                params["cursor"] = cursor
            response = await client.get(
                f"{base_url.rstrip('/')}/collections", params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
            response.raise_for_status()
            data = (response.json() or {}).get("data") or {}
            found += data.get("collections") or []
            cursor = data.get("nextCursor")
            if not cursor:
                return found
    raise ValueError(f"The Library has more than {MAX_PAGES} pages")


# ---------------------------------------------------------------------------
# Keyword search (BM25)
# ---------------------------------------------------------------------------

_STOP_WORDS = frozenset(
    "a about above after again against all am an and any are as at be because been before being "
    "below between both but by can could did do does doing down during each few for from further "
    "had has have having he her here hers herself him himself his how i if in into is it its itself "
    "just me more most my myself no nor not now of off on once only or other our ours out over own "
    "same she should so some such than that the their theirs them themselves then there these they "
    "this those through to too under until up very was we were what when where which while who whom "
    "why will with would you your yours yourself".split()
)


def _stem(word: str) -> str:
    """A light stemmer: plurals, -ing and -ed, so "sleeping" and "sleeps" both match "sleep"."""
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("ied") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("ing") and len(word) > 5:
        return word[:-3]
    if word.endswith("ed") and len(word) > 4 and not word.endswith("eed"):
        return word[:-2]
    if word.endswith("s") and len(word) > 3 and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def terms(text: str) -> list[str]:
    return [_stem(w) for w in re.findall(r"[a-z0-9]+", text.lower().replace("'", "")) if w not in _STOP_WORDS]


class _Keywords:
    K1 = 1.2
    B = 0.75

    def __init__(self, documents: list[list[str]]) -> None:
        self.counts = [Counter(d) for d in documents]
        self.lengths = [len(d) for d in documents]
        self.average = (sum(self.lengths) / len(documents)) if documents else 1.0
        frequency = Counter(t for d in documents for t in set(d))
        n = len(documents)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in frequency.items()}

    def score(self, query: list[str], index: int) -> float:
        counts, length = self.counts[index], self.lengths[index]
        total = 0.0
        for term in set(query):
            f = counts.get(term)
            if f:
                total += self.idf[term] * f * (self.K1 + 1) / (
                    f + self.K1 * (1 - self.B + self.B * length / self.average))
        return total


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))
    return dot / norm if norm else 0.0


# ---------------------------------------------------------------------------
# The Library and its search
# ---------------------------------------------------------------------------

class Library:
    """One loaded copy of the Library: its lessons, its topics and their search."""

    def __init__(self, lessons: list[Lesson], embed: Embed | None = None) -> None:
        self.lessons = lessons
        self._embed = embed
        self.vectors: list[list[float]] | None = None  # one per lesson, once embedded
        topics: dict[str, set[str]] = {}
        for lesson in lessons:
            topics.setdefault(lesson.topic, set()).add(lesson.collection_title)
        # topic -> its collections' titles, for the router's list of topics
        self.topics: dict[str, list[str]] = {t: sorted(c) for t, c in sorted(topics.items())}
        self._keywords = _Keywords([
            terms(" ".join((l.title, l.title, l.description, l.collection_title, l.topic, l.text)))
            for l in lessons
        ])

    async def _similarities(self, query: str, candidates: list[int]) -> dict[int, float] | None:
        """Each candidate's similarity to the search by meaning; None when it cannot be told."""
        if self.vectors is None or self._embed is None:
            return None
        try:
            async with asyncio.timeout(QUERY_EMBED_TIMEOUT_SECONDS):
                (vector,) = await self._embed([query], "RETRIEVAL_QUERY")
        except Exception as exc:  # a rate limit, an outage, a timeout: keywords alone
            logger.warning("library search could not be embedded (%s); searching by keywords", type(exc).__name__)
            return None
        return {i: _cosine(vector, self.vectors[i]) for i in candidates}

    async def search(self, query: str, topics: Iterable[str], conditions: Iterable[str] = ()) -> list[Lesson]:
        """The lessons on these topics that best match the query; only relevant ones. Each topic
        is ranked on its own, so with two topics ("depression and bipolar disorder") both get
        their best lessons (PER_TOPIC each) instead of one taking every place. They take turns,
        the user's own conditions first; one topic gets TOP_K."""
        own = set(conditions)
        order = sorted(dict.fromkeys(topics), key=lambda t: t not in own)  # stable: own first
        candidates = [i for i, l in enumerate(self.lessons) if l.topic in set(order)]
        if not candidates or not query.strip():
            return []
        query_terms = terms(query)
        keywords = {i: self._keywords.score(query_terms, i) for i in candidates}
        similar = await self._similarities(query, candidates)
        ranked = [self._rank([i for i in candidates if self.lessons[i].topic == t], keywords, similar)
                  for t in order]
        ranked = [r for r in ranked if r]
        per_topic = TOP_K if len(ranked) == 1 else PER_TOPIC
        turns = [r[:per_topic] for r in ranked]
        return [self.lessons[t[n]] for n in range(per_topic) for t in turns if n < len(t)]

    @staticmethod
    def _rank(group: list[int], keywords: dict[int, float], similar: dict[int, float] | None) -> list[int]:
        """One topic's relevant lessons, best first."""
        if not group:
            return []
        if similar is not None:
            best = max(similar[i] for i in group)
            top_keywords = max(keywords[i] for i in group) or 1.0
            scored = [(similar[i] + KEYWORD_WEIGHT * keywords[i] / top_keywords, i) for i in group
                      if similar[i] >= MIN_SIMILARITY and similar[i] >= best - RELATIVE_WINDOW]
        else:
            scored = [(keywords[i], i) for i in group if keywords[i] > 0]
        scored.sort(key=lambda pair: (-pair[0], pair[1]))
        return [i for _, i in scored]


class LibraryStore:
    """The current Library, loaded and refreshed through the Held API (see the module notes)."""

    def __init__(self, base_url: str, embed: Embed | None = None,
                 fetch: Callable[[str, str], Awaitable[list[dict]]] = fetch_collections) -> None:
        self.base_url = base_url
        self._embed = embed
        self._fetch = fetch
        self.library: Library | None = None
        self._loaded_at = 0.0
        self._failed_at: float | None = None
        self._load_task: asyncio.Task | None = None
        self._embed_task: asyncio.Task | None = None
        self._embed_failed_at: float | None = None
        self._vectors: dict[tuple[str, str], list[float]] = {}  # (lesson id, updatedAt) -> vector

    @staticmethod
    def _running(task: asyncio.Task | None) -> bool:
        return task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop()

    async def get(self, token: str | None) -> Library | None:
        """The current Library, or None when it is off or could not be loaded. token is the
        signed-in user's access token, used only to read the Library."""
        if not self.base_url or not token:
            return self.library
        now = time.monotonic()
        due = self.library is None or now - self._loaded_at >= REFRESH_SECONDS
        may_try = self._failed_at is None or now - self._failed_at >= RETRY_SECONDS
        if due and may_try and not self._running(self._load_task):
            self._load_task = asyncio.create_task(self._load(token), name="library_load")
        if self.library is None and self._running(self._load_task):
            try:  # only the first load is waited for, and not for long
                await asyncio.wait_for(asyncio.shield(self._load_task), FIRST_LOAD_WAIT_SECONDS)
            except Exception:
                pass
        if self.library is not None and self.library.vectors is None and (
                self._embed_failed_at is None or now - self._embed_failed_at >= RETRY_SECONDS):
            self._start_embedding(self.library)
        return self.library

    def _start_embedding(self, library: Library) -> None:
        if self._embed is not None and not self._running(self._embed_task):
            self._embed_task = asyncio.create_task(self._embed_lessons(library), name="library_embed")

    async def _load(self, token: str) -> None:
        try:
            lessons = parse_lessons(await self._fetch(self.base_url, token))
            if not lessons:
                raise ValueError("the Library has no published lessons")
        except Exception as exc:  # the message's text never holds the token
            self._failed_at = time.monotonic()
            logger.warning("Library could not be loaded: %s", exc)
            return
        library = Library(lessons, self._embed)
        keys = [(l.id, l.updated_at) for l in lessons]
        current = set(keys)
        self._vectors = {k: v for k, v in self._vectors.items() if k in current}
        if all(k in self._vectors for k in keys):
            library.vectors = [self._vectors[k] for k in keys]
        self.library, self._loaded_at, self._failed_at = library, time.monotonic(), None
        logger.info("Library loaded: %d topics, %d lessons", len(library.topics), len(lessons))
        if library.vectors is None:
            self._start_embedding(library)

    async def _embed_lessons(self, library: Library) -> None:
        """Embed the lessons not embedded before, batch by batch. On a failure the batches done
        are kept, and the rest is tried again RETRY_SECONDS later."""
        keys = [(l.id, l.updated_at) for l in library.lessons]
        missing = [i for i, k in enumerate(keys) if k not in self._vectors]
        for start in range(0, len(missing), EMBED_BATCH):
            batch = missing[start:start + EMBED_BATCH]
            try:
                vectors = await self._embed([library.lessons[i].document() for i in batch], "RETRIEVAL_DOCUMENT")
                if len(vectors) != len(batch):
                    raise ValueError("wrong number of embeddings")
            except Exception as exc:
                self._embed_failed_at = time.monotonic()
                logger.warning("Library lessons could not all be embedded (%s; %d of %d done); searching by "
                               "keywords until a later try", type(exc).__name__, start, len(missing))
                return
            self._vectors.update({keys[i]: v for i, v in zip(batch, vectors)})
        library.vectors = [self._vectors[k] for k in keys]
        self._embed_failed_at = None
        logger.info("Library embedded: %d new lessons", len(missing))
