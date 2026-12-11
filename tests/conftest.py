from __future__ import annotations

import os
import tempfile
from collections import deque
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from darwin_diary.db import create_pool, migrate
from darwin_diary.models import EventChange, EventDraft, ParseResult, PlanDraft
from darwin_diary.repo import Repo
from darwin_diary.service import Diary, Incoming

TZ = ZoneInfo("Europe/Moscow")


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        return url
    import pgserver

    srv = pgserver.get_server(tempfile.mkdtemp(prefix="darwin-pg-"), cleanup_mode="stop")
    return srv.get_uri()


@pytest.fixture
async def pool(database_url):
    pool = await create_pool(database_url)
    await migrate(pool)
    await pool.execute(
        "TRUNCATE reminders, event_revisions, events, bot_replies, source_messages, plan_items, plan_versions RESTART IDENTITY CASCADE"
    )
    yield pool
    await pool.close()


class FakeLLM:
    """Отдаёт заранее заданные ответы и запоминает контекст, который передал сервис."""

    def __init__(self) -> None:
        self.parse_results: deque[ParseResult | Exception] = deque()
        self.plan_results: deque[PlanDraft] = deque()
        self.transcripts: deque[str] = deque()
        self.contexts: list[dict[str, Any]] = []
        self.plan_contexts: list[dict[str, Any]] = []
        self.report_facts: list[dict[str, Any]] = []

    async def transcribe(self, data: bytes, filename: str) -> str:
        return self.transcripts.popleft()

    async def parse_message(self, context: dict[str, Any]) -> ParseResult:
        self.contexts.append(context)
        r = self.parse_results.popleft()
        if isinstance(r, Exception):
            raise r
        return r

    async def parse_plan(self, context: dict[str, Any]) -> PlanDraft:
        self.plan_contexts.append(context)
        return self.plan_results.popleft()

    async def summarize_report(self, facts: dict[str, Any]) -> str:
        self.report_facts.append(facts)
        return "Резюме по данным."


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def llm() -> FakeLLM:
    return FakeLLM()


@pytest.fixture
def clock() -> Clock:
    return Clock(datetime(2026, 12, 10, 18, 0, tzinfo=TZ))


@pytest.fixture
def diary(pool, llm, clock) -> Diary:
    return Diary(Repo(pool), llm, tz=TZ, dog_name="Дарвин", clock=clock)


def ev(category: str, **kw: Any) -> EventDraft:
    base = dict(
        category=category, occurred_at_local=None, time_approximate=False, present=True, item=None,
        plan_item_id=None, amount_value=None, amount_unit=None, amount_text=None, eaten_fraction=None,
        stool_consistency=None, appetite_level=None, details=None, source_quote=category,
    )
    base.update(kw)
    return EventDraft(**base)


def parsed(*events: EventDraft, intent: str = "diary", changes: list[EventChange] | None = None,
           question: str | None = None, report_from: str | None = None, report_to: str | None = None,
           reminders: list | None = None, fulfilled: list[int] | None = None) -> ParseResult:
    return ParseResult(intent=intent, new_events=list(events), changes=changes or [],
                       reminders=reminders or [], fulfilled_reminder_ids=fulfilled or [],
                       clarification_question=question, report_from=report_from, report_to=report_to)


_msg_ids = iter(range(1000, 100000))


def incoming(text: str | None, *, at: datetime, author: tuple[int, str] = (1, "Анна"), private: bool = False,
             reply_to: int | None = None, tg_id: int | None = None, kind: str = "text") -> Incoming:
    return Incoming(
        chat_id=-100, tg_message_id=tg_id if tg_id is not None else next(_msg_ids), author_id=author[0],
        author_name=author[1], kind=kind, sent_at=at.astimezone(timezone.utc), is_private=private,
        reply_to_bot_message_id=reply_to, text=text, voice=b"ogg" if kind == "voice" else None,
    )
