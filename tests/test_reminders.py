from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta

import pytest

from darwin_diary.config import ConfigError, _parse_names
from darwin_diary.models import ReminderDraft, reminder_due

from .conftest import TZ, ev, incoming, parsed


def rd(item="Симпарика", due=None, days=None, months=None, base=None, note=None):
    return ReminderDraft(item=item, due_local=due, in_days=days, in_months=months, base_local=base, note=note)


def test_due_date_is_computed_by_code():
    base = date(2026, 12, 10)
    assert reminder_due(rd(due="2027-02-12"), base) == date(2027, 2, 12)
    assert reminder_due(rd(months=3), base) == date(2027, 3, 10)
    assert reminder_due(rd(months=1, base="2027-01-31"), base) == date(2027, 2, 28)  # нет 31 февраля
    assert reminder_due(rd(days=42), base) == date(2027, 1, 21)
    assert reminder_due(rd(), base) is None
    assert reminder_due(rd(due="когда-нибудь"), base) is None


def test_author_names_setting():
    assert _parse_names("1002:Маша, 1001:Олег") == {1002: "Маша", 1001: "Олег"}
    with pytest.raises(ConfigError):
        _parse_names("Маша")


async def test_reminder_created_from_message_and_sent_daily(diary, llm, clock):
    llm.parse_results.append(parsed(
        ev("medication", item="Симпарика", amount_value=1, amount_unit="pcs"),
        reminders=[rd(months=2, note="от клещей")],
    ))
    reply = await diary.handle_message(incoming("дали симпарику, следующая через 2 месяца", at=clock.now,
                                                author=(1002, "Маша")))
    assert "Записано (Маша)" in reply.text and "⏰ Напомню 10.02.2027 в 10:00: Симпарика" in reply.text
    [r] = await diary.repo.pending_reminders()
    assert r.due_date == date(2027, 2, 10) and r.note == "от клещей"

    assert await diary.due_reminders() == []
    clock.now = datetime(2027, 2, 10, 9, 59, tzinfo=TZ)
    assert await diary.due_reminders() == []
    clock.now = datetime(2027, 2, 10, 10, 0, tzinfo=TZ)
    [due] = await diary.due_reminders()
    msg = diary.reminder_message(due)
    assert "Пора дать: <b>Симпарика</b> (сегодня)" in msg.text and msg.buttons[0][1] == f"rem:done:{r.id}"
    await diary.repo.mark_reminder_notified(r.id, clock.now)
    clock.now += timedelta(hours=5)
    assert await diary.due_reminders() == []  # сегодня уже напомнили
    clock.now = datetime(2027, 2, 11, 10, 0, tzinfo=TZ)
    [again] = await diary.due_reminders()  # никто не отметил — повтор на следующий день
    assert "просрочено на 1 дн." in diary.reminder_message(again).text
    assert "Напоминание №2" in diary.reminder_message(again).text


async def test_message_about_given_med_closes_reminder(diary, llm, clock):
    async with diary.repo.pool.acquire() as conn:
        r = await diary.repo.create_reminder(conn, item="Симпарика", due_date=date(2026, 12, 10), note=None,
                                             author_id=1, author_name="Олег", source_id=None)
    llm.parse_results.append(parsed(ev("medication", item="симпарику"), fulfilled=[r.id, 999]))
    reply = await diary.handle_message(incoming("дала симпарику", at=clock.now, author=(2, "Маша")))
    assert "Напоминание закрыто: Симпарика" in reply.text
    assert llm.contexts[-1]["pending_reminders"][0]["id"] == r.id
    closed = await diary.repo.pool.fetchrow("SELECT * FROM reminders WHERE id = $1", r.id)
    assert closed["status"] == "done" and closed["closed_by_name"] == "Маша" and closed["closed_event_id"]


async def test_done_button_records_dose(diary, clock):
    async with diary.repo.pool.acquire() as conn:
        r = await diary.repo.create_reminder(conn, item="Симпарика", due_date=date(2026, 12, 10), note=None,
                                             author_id=1, author_name="Олег", source_id=None)
    text = await diary.reminder_done(r.id, chat_id=-100, bot_message_id=777, actor_id=2, actor_name="Маша")
    assert "Симпарика: дали — Маша" in text
    [e] = await diary.repo.recent_events(5)
    assert e.category == "medication" and e.item == "Симпарика" and e.author_name == "Маша"
    assert "уже закрыто" in await diary.reminder_done(r.id, chat_id=-100, bot_message_id=777, actor_id=1,
                                                      actor_name="Олег")
    assert len(await diary.repo.recent_events(5)) == 1


async def test_list_and_cancel(diary):
    async with diary.repo.pool.acquire() as conn:
        r = await diary.repo.create_reminder(conn, item="Прививка", due_date=date(2027, 3, 1), note="бешенство",
                                             author_id=1, author_name="Олег", source_id=None)
    assert "01.03.2027: Прививка — бешенство" in (await diary.list_reminders()).text
    assert "отменено" in (await diary.cancel_reminder(r.id, "Олег")).text
    assert "не найдено" in (await diary.cancel_reminder(r.id, "Олег")).text
    assert "нет" in (await diary.list_reminders()).text


async def test_history_import_skips_past_reminders(diary, llm, clock):
    inc = incoming("2026-01-01 симпарика, следующая 2026-02-12", at=datetime(2026, 1, 1, 12, tzinfo=TZ))
    inc.historical = True
    llm.parse_results.append(parsed(ev("medication", item="Симпарика", occurred_at_local="2026-01-01 12:00"),
                                    reminders=[rd(due="2026-02-12"), rd(item="Прививка", due="2027-01-15")]))
    await diary.handle_message(inc)
    assert [r.item for r in await diary.repo.pending_reminders()] == ["Прививка"]
