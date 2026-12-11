"""Сквозная проверка Telegram-обвязки: настоящий aiogram Dispatcher, фейковая сеть Telegram."""
from __future__ import annotations

from datetime import datetime, timezone
from itertools import count

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.enums import ParseMode
from aiogram.methods import (
    AnswerCallbackQuery, EditMessageText, GetFile, SendChatAction, SendDocument, SendMessage,
)
from aiogram.types import CallbackQuery, Chat, File, Message, Update, User, Voice

from darwin_diary.bot import _chunks, build_router
from darwin_diary.models import EventChange, PlanDraft, PlanItemDraft

from .conftest import ev, parsed

BOT_ID = 123456
GROUP = Chat(id=-100, type="group", title="Дарвин")
ANNA = User(id=1, is_bot=False, first_name="Анна")
PETR = User(id=2, is_bot=False, first_name="Пётр")
STRANGER = User(id=99, is_bot=False, first_name="Чужой")
BOT_USER = User(id=BOT_ID, is_bot=True, first_name="DarwinBot")


class FakeSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.requests: list = []
        self.ids = count(5000)

    async def make_request(self, bot, method, timeout=None):
        self.requests.append(method)
        if isinstance(method, (SendMessage, SendDocument)):
            return Message(message_id=next(self.ids), date=datetime.now(timezone.utc), chat=GROUP,
                           from_user=BOT_USER, text=getattr(method, "text", None))
        if isinstance(method, GetFile):
            return File(file_id=method.file_id, file_unique_id="u", file_path="voice/1.ogg")
        if isinstance(method, (SendChatAction, AnswerCallbackQuery)):
            return True
        if isinstance(method, EditMessageText):
            return True
        raise AssertionError(f"неожиданный запрос {type(method).__name__}")

    async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
        yield b"OggS-fake"

    async def close(self) -> None:
        pass

    def sent(self, kind):
        return [r for r in self.requests if isinstance(r, kind)]


@pytest.fixture
def topic():
    return {}


@pytest.fixture
def tg(diary, topic):
    session = FakeSession()
    bot = Bot(f"{BOT_ID}:TEST-token", session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(build_router(diary, frozenset({ANNA.id, PETR.id}), **topic))
    upd = count(1)
    msg_ids = count(100)

    async def send(user=ANNA, text=None, reply_to: Message | None = None, voice=False, edit_of: int | None = None,
                   chat=GROUP, thread: int | None = None):
        msg = Message(
            message_id=edit_of if edit_of is not None else next(msg_ids),
            date=diary.clock().astimezone(timezone.utc), chat=chat, from_user=user, text=text,
            message_thread_id=thread, is_topic_message=True if thread is not None else None,
            reply_to_message=reply_to,
            voice=Voice(file_id="v1", file_unique_id="v1", duration=3) if voice else None,
        )
        update = Update(update_id=next(upd), **({"edited_message": msg} if edit_of is not None else {"message": msg}))
        await dp.feed_update(bot, update)
        return msg

    async def press(data: str, user=ANNA, message_id: int = 5000, thread: int | None = None):
        cb = CallbackQuery(id="cb1", from_user=user, chat_instance="ci", data=data,
                           message=Message(message_id=message_id, date=datetime.now(timezone.utc), chat=GROUP,
                                           from_user=BOT_USER, text="...", message_thread_id=thread,
                                           is_topic_message=True if thread is not None else None))
        await dp.feed_update(bot, Update(update_id=next(upd), callback_query=cb))

    return session, send, press


async def test_stranger_is_ignored_but_can_get_id(tg, llm):
    session, send, _ = tg
    await send(STRANGER, "Дарвин съел носок")
    assert session.requests == [] and llm.contexts == []
    await send(STRANGER, "/whoami")
    [m] = session.sent(SendMessage)
    assert "99" in m.text and "доступа нет" in m.text


async def test_text_reply_and_correction_via_reply(tg, llm, diary, pool):
    session, send, _ = tg
    llm.parse_results.append(parsed(ev("feeding", item="корм", amount_value=120, amount_unit="g", eaten_fraction=1)))
    await send(ANNA, "покормила 120 г")
    [confirm] = session.sent(SendMessage)
    assert "Записано (Анна)" in confirm.text
    bot_msg_id = 5000
    assert await pool.fetchval("SELECT count(*) FROM bot_replies WHERE bot_message_id = $1", bot_msg_id) == 1

    [e] = await diary.repo.recent_events(5)
    llm.parse_results.append(parsed(changes=[EventChange(
        event_id=e.id, action="update",
        event=ev("feeding", item="корм", amount_value=100, amount_unit="g", eaten_fraction=1))]))
    bot_message = Message(message_id=bot_msg_id, date=datetime.now(timezone.utc), chat=GROUP, from_user=BOT_USER,
                          text=confirm.text)
    await send(PETR, "не 120, а 100", reply_to=bot_message)
    assert llm.contexts[-1]["reply_to"]["events"][0]["id"] == e.id
    assert "Исправлено" in session.sent(SendMessage)[-1].text
    [after] = await diary.repo.recent_events(5)
    assert after.amount_value == 100


async def test_edited_message_flows_to_service(tg, llm, diary):
    session, send, _ = tg
    llm.parse_results.append(parsed(ev("treat", item="сыр", eaten_fraction=1)))
    msg = await send(ANNA, "дала сыр")
    [e] = await diary.repo.recent_events(5)
    llm.parse_results.append(parsed(changes=[EventChange(event_id=e.id, action="delete", event=None)]))
    await send(ANNA, "ничего не давала", edit_of=msg.message_id)
    assert "Удалено" in session.sent(SendMessage)[-1].text


async def test_voice_is_downloaded_and_transcribed(tg, llm):
    session, send, _ = tg
    llm.transcripts.append("стул нормальный")
    llm.parse_results.append(parsed(ev("stool", stool_consistency="formed")))
    await send(PETR, voice=True)
    assert session.sent(GetFile)
    text = session.sent(SendMessage)[-1].text
    assert "стул нормальный" in text and "оформленный" in text


async def test_plan_confirmation_buttons(tg, llm, diary):
    session, send, press = tg
    llm.plan_results.append(PlanDraft(valid_from_local=None, general_notes=None, clarification_question=None,
                                      items=[PlanItemDraft(kind="food", name="Корм", amount_value=200, amount_unit="g",
                                                           per="day", times_per_day=2, schedule=None, course_days=None, course_end_local=None, notes=None)]))
    await send(ANNA, "/plan корм 200 г в день в два приёма")
    m = session.sent(SendMessage)[-1]
    data = m.reply_markup.inline_keyboard[0][0].callback_data
    assert data.startswith("plan:ok:")
    await press(data, user=STRANGER)
    assert session.sent(AnswerCallbackQuery)[-1].show_alert is True
    assert await diary.repo.plan_at(diary.clock()) is None
    await press(data, user=PETR)
    assert "Сохранён" in session.sent(EditMessageText)[-1].text
    assert (await diary.repo.plan_at(diary.clock())).items[0].name == "Корм"


async def test_report_command_sends_document(tg, llm):
    session, send, _ = tg
    llm.parse_results.append(parsed(ev("vomit", details="один раз")))
    await send(ANNA, "его вырвало")
    await send(ANNA, "/report неделя")
    [doc] = session.sent(SendDocument)
    assert doc.document.filename.endswith(".html")
    assert "Рвота: отмечено 1 раз" in session.sent(SendMessage)[-1].text


async def test_group_chit_chat_produces_no_reply(tg, llm):
    session, send, _ = tg
    llm.parse_results.append(parsed(intent="other"))
    await send(ANNA, "купи хлеба по дороге")
    assert session.sent(SendMessage) == []


def test_long_text_is_split_by_lines():
    text = "\n".join(f"строка {i} " + "x" * 90 for i in range(100))
    parts = _chunks(text)
    assert len(parts) > 1 and all(len(p) <= 4001 for p in parts)
    assert "".join(parts).rstrip("\n") == text


@pytest.mark.parametrize("topic", [{"diary_chat_id": -100, "diary_thread_id": 7}])
async def test_bot_works_only_in_its_topic(tg, llm):
    session, send, _ = tg
    await send(ANNA, "купила корм по акции", thread=3)  # другой топик
    await send(ANNA, "покормила", chat=Chat(id=-200, type="supergroup", title="Другая"), thread=7)  # другой чат
    assert session.requests == [] and llm.contexts == []

    llm.parse_results.append(parsed(ev("feeding", eaten_fraction=1)))
    await send(ANNA, "покормила", thread=7)
    [action] = session.sent(SendChatAction)
    [reply] = session.sent(SendMessage)
    assert action.message_thread_id == 7 and reply.message_thread_id == 7 and "Записано" in reply.text

    llm.parse_results.append(parsed(ev("stool", stool_consistency="formed")))
    await send(PETR, "стул норм", chat=Chat(id=2, type="private"))  # личка с ботом тоже работает
    assert "Записано" in session.sent(SendMessage)[-1].text

    await send(ANNA, "/whoami", thread=3)
    text = session.sent(SendMessage)[-1].text
    assert "ID этого топика: <code>3</code>" in text and "Дневник ведётся здесь: нет" in text


@pytest.mark.parametrize("topic", [{"diary_chat_id": -100, "diary_thread_id": 7,
                                    "author_names": {2: "Маша"}}])
async def test_reminder_is_sent_to_topic_and_button_closes_it(tg, llm, diary, clock):
    import asyncio
    from datetime import date

    from darwin_diary.bot import reminder_loop

    session, send, press = tg
    llm.parse_results.append(parsed(ev("stool", stool_consistency="formed")))
    await send(PETR, "стул норм", thread=7)
    assert "Записано (Маша)" in session.sent(SendMessage)[-1].text  # имя из AUTHOR_NAMES, а не из профиля

    async with diary.repo.pool.acquire() as conn:
        r = await diary.repo.create_reminder(conn, item="Симпарика", due_date=date(2026, 12, 10), note=None,
                                             author_id=1, author_name="Олег", source_id=None)
    bot = Bot(f"{BOT_ID}:TEST-token", session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    task = asyncio.create_task(reminder_loop(bot, diary, -100, 7, interval=0.01))
    await asyncio.sleep(0.1)
    task.cancel()
    reminders = [m for m in session.sent(SendMessage) if "Пора дать" in m.text]
    assert len(reminders) == 1  # повторная проверка в тот же день не дублирует
    assert reminders[0].message_thread_id == 7
    data = reminders[0].reply_markup.inline_keyboard[0][0].callback_data
    await press(data, user=STRANGER, thread=7)
    assert session.sent(AnswerCallbackQuery)[-1].show_alert is True
    await press(data, user=PETR, thread=3)  # кнопка не из топика дневника не срабатывает
    assert (await diary.repo.get_reminder(r.id)).status == "pending"
    await press(data, user=PETR, thread=7)
    assert "дали — Маша" in session.sent(EditMessageText)[-1].text
    assert (await diary.repo.get_reminder(r.id)).status == "done"
