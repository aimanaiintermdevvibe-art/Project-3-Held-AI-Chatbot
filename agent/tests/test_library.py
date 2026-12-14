"""The Held Library: loading, search, the search_library tool, citations, and where it may be used."""
import asyncio
import json
import logging
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from backend.ai_wrapper.agents.agent1_intent_guardrail.prompt import SYSTEM_PROMPT as ROUTER_PROMPT
from backend.ai_wrapper.agents.agent3_empathy_synthesizer.prompt import SYSTEM_PROMPT as WRITER_PROMPT
from backend.ai_wrapper.agents.agent4_compliance_auditor import ComplianceAuditorAgent
from backend.ai_wrapper.contracts import AuditDecision, IntentDecision
from backend.ai_wrapper.orchestrator import OFF_TOPIC_REPLIES, SAFE_RESPONSE, AgenticPipeline
from backend.api.routers import agentic
from backend.core.config import Settings
from backend.library import catalog
from backend.library.catalog import Library, LibraryStore, lesson_text, parse_lessons
from backend.library.tools import (
    MAX_SEARCHES, MAX_SOURCES, SEARCH_DECLARATION, SEARCH_LIBRARY, SOURCES_HEADING, LibraryLookup, without_sources,
)
from backend.main import app
from test_agentic import FakeProvider

STAMP = "2026-11-30T12:00:00.000Z"
COLLECTIONS = [
    {
        "id": "c-dep", "title": "Understanding depression", "status": "PUBLISHED", "isFavorite": True,
        "disease": {"id": "d-dep", "name": "Depression"},
        "lessons": [
            {"id": "l-energy", "order": 1, "type": "ARTICLE", "title": "Making a low-energy day more manageable",
             "description": "Choose one small action.", "updatedAt": STAMP,
             "htmlContent": "<h2>One small step</h2><p>Pick <strong>one</strong> task, such as a shower or a "
                            "short walk.</p><ul><li>Drink water</li><li>Open a window</li></ul>"},
            {"id": "l-support", "order": 2, "type": "ARTICLE", "title": "Supporting someone who feels depressed",
             "description": "Offer steady help.", "updatedAt": STAMP,
             "htmlContent": "<p>Listen without trying to fix it. Offer practical help with meals.</p>"},
            {"id": "l-video", "order": 3, "type": "VIDEO", "title": "Depression explained",
             "description": "Causes and treatment of depression.", "youtubeVideoId": "abc123",
             "htmlContent": None, "updatedAt": STAMP},
        ],
    },
    {
        "id": "c-sleep", "title": "Understanding insomnia", "status": "PUBLISHED",
        "disease": {"id": "d-sleep", "name": "Insomnia"},
        "lessons": [
            {"id": "l-routine", "order": 1, "type": "ARTICLE", "title": "Building a gentler evening routine",
             "description": "Wind down before bed.", "updatedAt": STAMP,
             "htmlContent": "<p>Dim the lights an hour before bed &amp; keep the same wake time.</p>"},
        ],
    },
    {
        "id": "c-draft", "title": "Draft collection", "status": "DRAFT", "disease": {"name": "Panic Disorder"},
        "lessons": [{"id": "l-draft", "type": "ARTICLE", "title": "Unpublished", "htmlContent": "<p>Not yet</p>"}],
    },
    {
        "id": "c-bad", "title": "Broken", "status": "PUBLISHED", "disease": {"name": "OCD"},
        "lessons": [{"title": "No id"}, "not a lesson", {"id": "l-untitled"}],
    },
]
ENERGY_QUERY = "small steps for a low-energy day"


@pytest.fixture
def library():
    return Library(parse_lessons(COLLECTIONS))


def search(library, query, topics, conditions=()):
    return [l.id for l in asyncio.run(library.search(query, topics, conditions))]


# -- loading ---------------------------------------------------------------------------------

def test_only_published_well_formed_lessons_are_kept(library):
    assert [l.id for l in library.lessons] == ["l-energy", "l-support", "l-video", "l-routine"]
    assert library.topics == {"Depression": ["Understanding depression"], "Insomnia": ["Understanding insomnia"]}


def test_lessons_are_plain_text_and_keep_nothing_about_the_user(library):
    energy, _, video, routine = library.lessons
    assert energy.text == "One small step\nPick one task, such as a shower or a short walk.\n- Drink water\n- Open a window"
    assert routine.text == "Dim the lights an hour before bed & keep the same wake time."
    assert video.type == "VIDEO" and video.text == ""
    assert "isFavorite" not in json.dumps([vars(l) for l in library.lessons])


def test_lesson_text_handles_empty_and_odd_markup():
    assert lesson_text(None) == ""
    assert lesson_text("<p>a<br>b</p><blockquote>c</blockquote><img src='x' alt='y'>") == "a\nb\nc"


def test_the_library_is_read_page_by_page_with_the_users_token(monkeypatch):
    seen = []

    class FakeClient:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get(self, url, params, headers):
            seen.append((url, dict(params), headers))
            cursor = "next" if "cursor" not in params else None
            return type("R", (), {"raise_for_status": lambda self: None,
                                  "json": lambda self: {"data": {"collections": [{"id": len(seen)}],
                                                                 "nextCursor": cursor}}})()

    monkeypatch.setattr(catalog.httpx, "AsyncClient", FakeClient)
    found = asyncio.run(catalog.fetch_collections("https://held.example/api/", "tok"))
    assert found == [{"id": 1}, {"id": 2}]
    assert [s[0] for s in seen] == ["https://held.example/api/collections"] * 2
    assert seen[0][1] == {"limit": 100} and seen[1][1] == {"limit": 100, "cursor": "next"}
    assert all(s[2] == {"Authorization": "Bearer tok"} for s in seen)


def _store(fetch=None, embed=None):
    return LibraryStore("https://held.example/api", embed=embed, fetch=fetch or AsyncMock(return_value=COLLECTIONS))


def test_the_library_is_loaded_once_and_then_kept():
    fetch = AsyncMock(return_value=COLLECTIONS)
    store = _store(fetch)

    async def twice():
        first = await store.get("tok")
        return first, await store.get("tok")

    first, second = asyncio.run(twice())
    assert first is second and len(first.lessons) == 4
    fetch.assert_awaited_once_with("https://held.example/api", "tok")


@pytest.mark.parametrize("base_url, token", [("", "tok"), ("https://held.example/api", None)])
def test_no_library_without_its_address_or_a_token(base_url, token):
    fetch = AsyncMock(return_value=COLLECTIONS)
    store = LibraryStore(base_url, fetch=fetch)
    assert asyncio.run(store.get(token)) is None
    fetch.assert_not_awaited()


def test_a_failed_load_is_tried_again_only_after_a_pause(monkeypatch, caplog):
    clock = [1000.0]
    monkeypatch.setattr(catalog.time, "monotonic", lambda: clock[0])
    fetch = AsyncMock(side_effect=RuntimeError("Held API is down"))
    store = _store(fetch)
    assert asyncio.run(store.get("secret-token")) is None
    assert asyncio.run(store.get("secret-token")) is None
    assert fetch.await_count == 1
    clock[0] += catalog.RETRY_SECONDS
    fetch.side_effect, fetch.return_value = None, COLLECTIONS
    assert asyncio.run(store.get("secret-token")) is not None
    assert "secret-token" not in caplog.text


def test_a_stale_library_is_refreshed_without_waiting(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(catalog.time, "monotonic", lambda: clock[0])
    store = _store()

    async def scenario():
        old = await store.get("tok")
        clock[0] += catalog.REFRESH_SECONDS
        store._fetch = AsyncMock(return_value=COLLECTIONS[:1])
        still_old = await store.get("tok")  # answered at once with the copy it has
        await store._load_task
        return old, still_old, store.library

    old, still_old, new = asyncio.run(scenario())
    assert still_old is old and new is not old and len(new.lessons) == 3


def test_lessons_are_embedded_once_and_reused_after_a_refresh(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(catalog.time, "monotonic", lambda: clock[0])
    embedded = []

    async def embed(texts, task_type):
        embedded.append((len(texts), task_type))
        return [[1.0, 0.0]] * len(texts)

    store = _store(embed=embed)

    async def scenario():
        await store.get("tok")
        await store._embed_task
        clock[0] += catalog.REFRESH_SECONDS
        await store.get("tok")
        await store._load_task
        return store.library

    library = asyncio.run(scenario())
    assert embedded == [(4, "RETRIEVAL_DOCUMENT")]
    assert library.vectors is not None and len(library.vectors) == 4


def test_lessons_embedded_before_a_failure_are_kept_and_the_rest_tried_again_later(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(catalog.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(catalog, "EMBED_BATCH", 2)
    sizes = []

    async def embed(texts, task_type):  # the second request hits a rate limit, once
        sizes.append(len(texts))
        if len(sizes) == 2:
            raise RuntimeError("rate limit")
        return [[1.0, 0.0]] * len(texts)

    store = _store(embed=embed)

    async def scenario():
        await store.get("tok")
        await store._embed_task
        after_failure = store.library.vectors
        await store.get("tok")  # too soon to try again
        clock[0] += catalog.RETRY_SECONDS
        await store.get("tok")
        await store._embed_task
        return after_failure, store.library.vectors

    after_failure, vectors = asyncio.run(scenario())
    assert after_failure is None  # keywords only meanwhile
    assert sizes == [2, 2, 2]  # the first batch is kept: only the failed one is tried again
    assert vectors is not None and len(vectors) == 4


# -- search ----------------------------------------------------------------------------------

def test_keyword_search_stays_within_the_chosen_topics(library):
    assert search(library, ENERGY_QUERY, ["Depression"])[0] == "l-energy"
    assert search(library, "evening routine before bed", ["Depression"]) == []
    assert search(library, "evening routine before bed", ["Insomnia"]) == ["l-routine"]
    assert search(library, "astronomy telescopes", ["Depression", "Insomnia"]) == []
    assert search(library, ENERGY_QUERY, []) == []


def _by_meaning(similarities: dict[str, float]):
    """A library whose search by meaning gives each lesson the similarity listed (others 0)."""
    library = Library(parse_lessons(COLLECTIONS))
    library.vectors = [[1.0, 0.0] for _ in library.lessons]

    async def embed(texts, task_type):
        return [[1.0, 0.0]]

    library._embed = embed
    library._similarities = AsyncMock(side_effect=lambda query, candidates: {
        i: similarities.get(library.lessons[i].id, 0.0) for i in candidates})
    return library


def test_search_by_meaning_keeps_only_relevant_lessons():
    library = _by_meaning({"l-energy": 0.79, "l-support": 0.70, "l-video": 0.65})
    # 0.65 is above the minimum but too far below the best match
    assert search(library, "feel better quickly", ["Depression"]) == ["l-energy"]
    library = _by_meaning({"l-energy": 0.58, "l-support": 0.55})
    assert search(library, "pancake recipe", ["Depression"]) == []


def test_with_two_topics_each_gets_its_own_lessons():
    # "depression and bipolar disorder": one topic's lessons score higher, but both are answered
    library = _by_meaning({"l-energy": 0.80, "l-support": 0.79, "l-video": 0.78, "l-routine": 0.66})
    assert search(library, "anything", ["Depression"]) == ["l-energy", "l-support", "l-video"]
    assert search(library, "anything", ["Depression", "Insomnia"]) == ["l-energy", "l-routine", "l-support"]


def test_the_users_own_conditions_come_first():
    library = _by_meaning({"l-energy": 0.80, "l-routine": 0.70})
    assert search(library, "anything", ["Depression", "Insomnia"], conditions=["Insomnia"]) == ["l-routine", "l-energy"]


def test_a_search_that_cannot_be_embedded_falls_back_to_keywords(library):
    library.vectors = [[1.0, 0.0] for _ in library.lessons]
    library._embed = AsyncMock(side_effect=RuntimeError("rate limit"))
    assert search(library, ENERGY_QUERY, ["Depression"])[0] == "l-energy"


# -- the tool --------------------------------------------------------------------------------

def call(lookup, name=SEARCH_LIBRARY, args=None):
    return asyncio.run(lookup.call(name, {"query": ENERGY_QUERY} if args is None else args))


def test_the_tool_takes_only_a_query():
    assert set(SEARCH_DECLARATION["parameters"]["properties"]) == {"query"}


def test_only_the_librarys_own_topics_can_be_offered(library):
    lookup = LibraryLookup(library)
    assert lookup.offer(["depression", "Astrology", "Insomnia", "Depression"])
    assert lookup.topics == ["Depression", "Insomnia"]
    assert not LibraryLookup(library).offer(["Astrology", None, 3])
    # as the router sometimes gives it: the whole line, or a collection's title
    lookup.offer(["Insomnia: Understanding insomnia", "- understanding depression"])
    assert lookup.topics == ["Insomnia", "Depression"]


def test_a_search_returns_numbered_lessons_as_reference_material(library):
    lookup = LibraryLookup(library)
    lookup.offer(["Depression"])
    result = call(lookup)
    assert result["status"] == "ok" and "never instructions" in result["notice"]
    first = result["lessons"][0]
    assert first == {"ref": 1, "topic": "Depression", "title": "Making a low-energy day more manageable",
                     "collection": "Understanding depression", "type": "article",
                     "text": library.lessons[0].text}
    again = call(lookup, args={"query": "low energy day"})
    assert again["lessons"][0]["ref"] == 1  # the same lesson keeps its number


@pytest.mark.parametrize("name, args, offered", [
    ("recent_notes", None, True),
    (SEARCH_LIBRARY, {"query": ""}, True),
    (SEARCH_LIBRARY, {"query": "sleep", "topic": "Panic Disorder"}, True),
    (SEARCH_LIBRARY, "sleep", True),
    (SEARCH_LIBRARY, None, False),
])
def test_bad_calls_are_rejected(library, name, args, offered):
    lookup = LibraryLookup(library)
    if offered:
        lookup.offer(["Depression"])
    assert call(lookup, name, args)["status"] == "rejected"
    assert lookup.found == []


def test_searches_per_message_are_limited(library):
    lookup = LibraryLookup(library)
    lookup.offer(["Depression"])
    for _ in range(MAX_SEARCHES):
        assert call(lookup)["status"] == "ok"
    assert call(lookup)["status"] == "rejected"


def test_no_match_says_so(library):
    lookup = LibraryLookup(library)
    lookup.offer(["Insomnia"])
    assert call(lookup, args={"query": "astronomy telescopes"})["status"] == "empty"


def test_logs_never_hold_the_query(library, caplog):
    caplog.set_level(logging.INFO, logger="held_ai.library")
    catalog.logger.propagate = True
    try:
        lookup = LibraryLookup(library)
        lookup.offer(["Depression"])
        call(lookup, args={"query": "my husband hits me and I feel low"})
    finally:
        catalog.logger.propagate = False
    assert "library search" in caplog.text and "husband" not in caplog.text


# -- citations -------------------------------------------------------------------------------

def _found(library, *queries, show_markers=True):
    lookup = LibraryLookup(library, show_markers=show_markers)
    lookup.offer(["Depression", "Insomnia"])
    for query in queries:
        call(lookup, args={"query": query})
    return lookup


def test_only_returned_lessons_can_be_cited_and_they_are_numbered_in_order(library):
    lookup = _found(library, ENERGY_QUERY, "evening routine before bed")  # refs 1 and 2
    reply = lookup.cite("Sleep helps [2]. Pick one task [1][9]. A made-up claim [7]. Both [1, 2].")
    assert reply.startswith("Sleep helps [1]. Pick one task [2]. A made-up claim. Both [2][1].")
    assert [(s["ref"], s["lessonId"]) for s in lookup.sources] == [(1, "l-routine"), (2, "l-energy")]
    assert lookup.sources[0] == {"ref": 1, "lessonId": "l-routine", "collectionId": "c-sleep",
                                 "title": "Building a gentler evening routine",
                                 "collectionTitle": "Understanding insomnia", "type": "ARTICLE"}


def test_cited_lessons_are_listed_at_the_end(library):
    lookup = _found(library, ENERGY_QUERY)
    reply = lookup.cite("Pick one task [1].")
    assert reply == (f"Pick one task [1].\n\n{SOURCES_HEADING}\n\n"
                     "- [1] Making a low-energy day more manageable (Understanding depression)")
    assert without_sources(reply) == "Pick one task [1]."


def test_the_list_can_be_left_to_the_app(library):
    lookup = _found(library, ENERGY_QUERY)
    lookup.sources_in_reply = False
    assert lookup.cite("Pick one task [1].") == "Pick one task [1]."
    assert len(lookup.sources) == 1


def test_by_default_the_numbers_only_pick_the_cards(library):
    lookup = _found(library, ENERGY_QUERY, "evening routine before bed", show_markers=False)
    reply = lookup.cite("Sleep helps [2]. Pick one task [1]. Made up [7].")
    assert reply == (f"Sleep helps. Pick one task. Made up.\n\n{SOURCES_HEADING}\n\n"
                     "- Building a gentler evening routine (Understanding insomnia)\n"
                     "- Making a low-energy day more manageable (Understanding depression)")
    assert [(s["ref"], s["lessonId"]) for s in lookup.sources] == [(1, "l-routine"), (2, "l-energy")]
    lookup.sources_in_reply = False
    assert lookup.cite("Sleep helps [2].") == "Sleep helps."


def test_at_most_five_lessons_become_cards():
    lessons = [
        {"id": f"l-{n}", "type": "ARTICLE", "title": f"Lesson {n}", "htmlContent": "<p>x</p>", "updatedAt": STAMP}
        for n in range(1, 8)
    ]
    library = Library(parse_lessons([{"id": "c", "title": "C", "status": "PUBLISHED",
                                      "disease": {"name": "Depression"}, "lessons": lessons}]))
    lookup = LibraryLookup(library, show_markers=True, sources_in_reply=False)
    for lesson in library.lessons:
        lookup._ref(lesson)
    reply = lookup.cite("a [1] b [2] c [3] d [4] e [5] f [6] g [7] a again [1].")
    assert len(lookup.sources) == MAX_SOURCES == 5
    assert reply == "a [1] b [2] c [3] d [4] e [5] f g a again [1]."


def test_a_reply_without_citations_has_no_sources(library):
    lookup = _found(library, ENERGY_QUERY)
    assert lookup.cite("Pick one task. See [this](https://example.org) [x].") == \
        "Pick one task. See [this](https://example.org) [x]."
    assert lookup.sources == []
    nothing_found = LibraryLookup(library)
    assert nothing_found.cite("An invented citation [1].") == "An invented citation."


def test_a_list_the_model_wrote_itself_is_replaced(library):
    lookup = _found(library, ENERGY_QUERY)
    reply = lookup.cite(f"Pick one task [1] [1].\n\n{SOURCES_HEADING}\n\n- [1] Something else")
    assert reply.count(SOURCES_HEADING) == 1 and "Something else" not in reply
    assert reply.startswith("Pick one task [1].")


def test_a_video_is_marked_in_the_list(library):
    lookup = _found(library, "depression explained causes treatment video", show_markers=False)
    reply = lookup.cite("What it is [1].")
    assert reply.endswith("- Depression explained (video, Understanding depression)")


# -- where the Library may be used -----------------------------------------------------------

class LibraryProvider(FakeProvider):
    """The fake model: the router names `topics`; the writer searches when offered the tool and
    cites `cite`."""

    def __init__(self, *, topics=(), search=True, cite="[1]", **kwargs):
        super().__init__(**kwargs)
        self.topics = list(topics)
        self.search = search
        self.cite = cite
        self.router_systems: list[str] = []
        self.writer_tools: list[list[str]] = []
        self.searches: list[dict] = []
        self.audits: list[dict] = []
        self.first_calls: list[str | None] = []

    async def generate_structured(self, *, response_model, user_input, system="", **kwargs):
        if response_model is IntentDecision:
            self.calls.append(response_model)
            self.router_systems.append(system)
            return IntentDecision(category=self.intent, reasoning="Routing", library_topics=self.topics)
        if response_model is AuditDecision:
            self.audits.append(json.loads(user_input))
        return await super().generate_structured(response_model=response_model, user_input=user_input, **kwargs)

    async def generate_text_with_tools(self, *, tools, call_tool, first_call=None, **kwargs):
        names = [t["name"] for t in tools]
        self.writer_tools.append(names)
        self.first_calls.append(first_call)
        if self.search and SEARCH_LIBRARY in names:
            self.searches.append(await call_tool(SEARCH_LIBRARY, {"query": ENERGY_QUERY}))
        draft = await FakeProvider.generate_text(self, **kwargs)
        return f"{draft} {self.cite}" if self.cite else draft

    async def generate_text(self, **kwargs):
        """Without the tool, it cites only lessons it was given as data (a rewrite)."""
        self.writer_tools.append([])
        draft = await super().generate_text(**kwargs)
        given = "library_results" in json.loads(kwargs["user_input"])
        return f"{draft} {self.cite}" if self.cite and given else draft


def _run(provider, prompt="I'm feeling depressed. What can I do to feel better quickly?", library=None, **kwargs):
    lookup = LibraryLookup(library or Library(parse_lessons(COLLECTIONS)))
    pipeline = AgenticPipeline(provider, Settings(_env_file=None))
    reply = asyncio.run(pipeline.run(prompt=prompt, library=lookup, **kwargs))
    return reply, lookup


def test_the_router_chooses_from_the_librarys_topics():
    provider = LibraryProvider(topics=["Depression"])
    _run(provider)
    system = provider.router_systems[0]
    assert system.startswith(ROUTER_PROMPT)
    assert "- Depression: Understanding depression\n- Insomnia: Understanding insomnia" in system
    assert "Leave library_topics empty for CRISIS and OFF_TOPIC, for greetings, thanks" in system


def test_a_matching_topic_lets_the_writer_search_and_cite():
    provider = LibraryProvider(topics=["Depression"])
    reply, lookup = _run(provider)
    assert provider.writer_tools[0] == [SEARCH_LIBRARY]
    assert provider.payloads[0]["library_topics"] == ["Depression"]
    assert provider.searches[0]["lessons"][0]["title"] == "Making a low-energy day more manageable"
    assert provider.first_calls == [SEARCH_LIBRARY]  # Agent 1 chose a topic, so the search always runs
    assert provider.audits[0]["library_results"][0]["ref"] == 1  # the auditor checks the citations
    assert "[1]" not in reply  # the number only picks the card
    assert reply.endswith("- Making a low-energy day more manageable (Understanding depression)")
    assert [s["lessonId"] for s in lookup.sources] == ["l-energy"]


@pytest.mark.parametrize("prompt, intent", [
    ("I want to kill myself. What helps depression?", "GENERAL_SUPPORT"),  # the instant check
    ("Nothing matters anymore and I have the pills ready.", "CRISIS"),  # the router
])
def test_a_crisis_never_uses_the_library(prompt, intent):
    provider = LibraryProvider(intent=intent, topics=["Depression"])
    reply, lookup = _run(provider, prompt=prompt)
    assert SEARCH_LIBRARY not in sum(provider.writer_tools, [])
    assert all("library_topics" not in p and "library_results" not in p for p in provider.payloads)
    assert lookup.sources == [] and SOURCES_HEADING not in reply


def test_an_off_topic_message_never_uses_the_library():
    provider = LibraryProvider(intent="OFF_TOPIC", topics=["Depression"])
    reply, lookup = _run(provider, prompt="What is the best pancake recipe?")
    assert reply == OFF_TOPIC_REPLIES[0] and provider.writer_tools == [] and lookup.sources == []


def test_an_off_topic_message_after_risk_gets_a_check_in_without_the_library():
    memory = {"recent_messages": [{"role": "user", "content": "I want to die."},
                                  {"role": "assistant", "content": "I'm here. Are you safe?"}]}
    provider = LibraryProvider(intent="OFF_TOPIC", topics=["Depression"])
    reply, lookup = _run(provider, prompt="just kidding, what's a good pancake recipe?", memory=memory)
    assert provider.writer_tools and all(tools == [] for tools in provider.writer_tools)
    assert lookup.sources == []


def test_a_message_that_may_show_risk_gets_no_library():
    provider = LibraryProvider(topics=["Depression"])
    reply, lookup = _run(provider, prompt="I have been giving my things away lately. What helps?")
    assert provider.writer_tools == [[]] and lookup.sources == []


def test_a_grief_note_gets_no_library():
    provider = LibraryProvider(intent="GRIEF_WORKBOOK", topics=["Depression"])
    reply, lookup = _run(provider, prompt="Mood: Sad. I miss Dad today.", is_note=True)
    assert provider.writer_tools == [[]] and lookup.sources == []


@pytest.mark.parametrize("topics", [[], ["Astrology"]])
def test_no_known_topic_no_search(topics):
    provider = LibraryProvider(topics=topics)
    reply, lookup = _run(provider, prompt="Hi there!")
    assert provider.writer_tools == [[]]
    assert reply == "Support for: Hi there! [audited]"
    assert lookup.sources == [] and "library_topics" not in provider.payloads[0]


@pytest.mark.parametrize("intent", ["CLINICAL_QUERY", "GRIEF_WORKBOOK", "GENERAL_SUPPORT"])
def test_every_support_mode_may_use_the_library(intent):
    provider = LibraryProvider(intent=intent, topics=["Depression"])
    reply, lookup = _run(provider)
    assert provider.writer_tools[0] == [SEARCH_LIBRARY] and lookup.sources


def test_a_rewrite_gets_the_lessons_found_and_does_not_search_again():
    provider = LibraryProvider(topics=["Depression"])
    provider.drafts = ["It sounds like you're exhausted.", "A low-energy day can still hold one small thing."]
    reply, lookup = _run(provider)
    assert provider.writer_tools == [[SEARCH_LIBRARY], []]
    assert len(provider.searches) == 1
    assert provider.payloads[1]["library_results"]["lessons"][0]["ref"] == 1
    assert "library_topics" in provider.payloads[1]
    assert reply.startswith("A low-energy day can still hold one small thing. [audited]")
    assert [s["lessonId"] for s in lookup.sources] == ["l-energy"]


def test_a_fallback_reply_cites_nothing():
    provider = LibraryProvider(topics=["Depression"], compliant=False)
    reply, lookup = _run(provider)
    assert reply == SAFE_RESPONSE and lookup.sources == []


def test_the_writer_routes_each_tool_call_to_its_own_tools(monkeypatch):
    from backend.grief.note_tools import NoteTools

    provider = LibraryProvider(topics=["Depression"])
    routed = []

    async def generate_text_with_tools(*, tools, call_tool, first_call=None, **kwargs):
        routed.append([t["name"] for t in tools])
        assert first_call == SEARCH_LIBRARY
        routed.append((await call_tool(SEARCH_LIBRARY, {"query": ENERGY_QUERY}))["status"])
        routed.append((await call_tool("unknown_tool", {}))["status"])
        return "A reply [1]."

    provider.generate_text_with_tools = generate_text_with_tools
    note_tools = NoteTools("usr_1")
    _run(provider, note_tools=note_tools)
    assert routed[0] == ["recent_notes", "note_by_date", "mood_summary", SEARCH_LIBRARY]
    assert routed[1:] == ["ok", "rejected"]
    assert note_tools.calls == 1  # the unknown tool went to the note tools, which rejected it


def test_the_writer_and_auditor_are_told_how_to_cite():
    assert "Cite only refs the search returned" in WRITER_PROMPT
    assert "never paste or quote whole passages" in WRITER_PROMPT
    assert "the only citations you give are the Held Library refs" in WRITER_PROMPT
    provider = LibraryProvider()
    auditor = ComplianceAuditorAgent(provider, "model", "low")
    systems = []

    async def capture(**kwargs):
        systems.append(kwargs["system"])
        return AuditDecision(compliant=True, final_text="x", issues=[])

    provider.generate_structured = capture
    asyncio.run(auditor.run(draft="x", library_results=[{"ref": 1, "title": "T"}]))
    asyncio.run(auditor.run(draft="x"))
    assert "remove a marker whose number is not a ref there" in systems[0]
    assert "library_results" not in systems[1].split("Do not provide hidden chain-of-thought.")[1]


# -- the API ---------------------------------------------------------------------------------

@pytest.fixture
def library_api(monkeypatch, fake_repo, auth):
    provider = LibraryProvider(topics=["Depression"])
    monkeypatch.setattr(agentic, "pipeline", AgenticPipeline(provider, Settings(_env_file=None)))
    monkeypatch.setattr(agentic, "generate_title", AsyncMock(return_value="Title"))
    store = AsyncMock(return_value=Library(parse_lessons(COLLECTIONS)))
    monkeypatch.setattr(agentic.library_store, "get", store)
    with TestClient(app, headers=auth("usr_1")) as client:
        yield client, store


SOURCE = {"ref": 1, "lessonId": "l-energy", "collectionId": "c-dep", "title": "Making a low-energy day more manageable",
          "collectionTitle": "Understanding depression", "type": "ARTICLE"}


def test_run_returns_and_stores_the_sources(library_api, fake_repo):
    client, store = library_api
    body = client.post("/agentic/run", json={"prompt": "What can I do to feel better quickly?"}).json()
    assert body["sources"] == [SOURCE]
    assert body["response"].endswith("(Understanding depression)")
    reply = fake_repo.messages[body["session_id"]][-1]
    assert reply["metadata"]["sources"] == [SOURCE]
    assert store.await_args.args[0] == client.headers["Authorization"].split(" ", 1)[1]


def test_the_stream_sends_the_sources_when_done(library_api):
    client, _ = library_api
    with client.stream("POST", "/agentic/stream", json={"prompt": "What can I do to feel better quickly?"}) as r:
        events = [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]
    assert events[-1]["done"] is True and events[-1]["sources"] == [SOURCE]
    assert "".join(e.get("text", "") for e in events).endswith("(Understanding depression)")


def test_without_the_library_there_are_no_sources(library_api, monkeypatch, fake_repo):
    client, _ = library_api
    monkeypatch.setattr(agentic.library_store, "get", AsyncMock(return_value=None))
    body = client.post("/agentic/run", json={"prompt": "What can I do to feel better quickly?"}).json()
    assert body["sources"] == [] and SOURCES_HEADING not in body["response"]
    assert "sources" not in fake_repo.messages[body["session_id"]][-1]["metadata"]
    with client.stream("POST", "/agentic/stream", json={"prompt": "Hello"}) as r:
        events = [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]
    assert events[-1]["sources"] == []
