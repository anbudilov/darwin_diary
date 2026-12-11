from __future__ import annotations

from datetime import datetime, timedelta

from darwin_diary.models import EventChange, PlanDraft, PlanItemDraft

from .conftest import TZ, ev, incoming, parsed


async def setup_plan(diary, llm, clock, valid_from="2026-12-01") -> int:
    llm.plan_results.append(PlanDraft(
        valid_from_local=valid_from, general_notes="Без курицы (назначение ветеринара)",
        clarification_question=None,
        items=[
            PlanItemDraft(kind="food", name="Корм Монж", amount_value=120, amount_unit="гр", per="serving",
                          times_per_day=2, schedule="8:00 и 19:00", course_days=None, course_end_local=None, notes=None),
            PlanItemDraft(kind="treat", name="Сушёное лёгкое", amount_value=2, amount_unit="шт", per="day",
                          times_per_day=None, schedule=None, course_days=None, course_end_local=None, notes=None),
            PlanItemDraft(kind="medication", name="Пробиотик", amount_value=1, amount_unit="шт", per="serving",
                          times_per_day=1, schedule=None, course_days=14, course_end_local=None, notes="с едой"),
        ],
    ))
    reply = await diary.plan_from_text("план ...", 1, "Анна")
    assert reply.buttons and reply.buttons[0][1].startswith("plan:ok:")
    plan_id = int(reply.buttons[0][1].split(":")[2])
    assert "240 г/день" in reply.text  # 120 г × 2 посчитано кодом
    text = await diary.decide_plan(plan_id, True, "Анна")
    assert "Сохранён" in text
    assert "уже обработан" in await diary.decide_plan(plan_id, False, "Пётр")
    return plan_id


async def food_item_id(diary) -> int:
    plan = await diary.repo.plan_at(diary.clock())
    return next(it.id for it in plan.items if it.kind == "food")


async def test_plan_draft_requires_confirmation(diary, llm, clock):
    assert "не задан" in (await diary.show_plan()).text
    llm.plan_results.append(PlanDraft(valid_from_local=None, general_notes=None, clarification_question=None,
                                      items=[PlanItemDraft(kind="food", name="Корм", amount_value=100,
                                                           amount_unit="g", per="day", times_per_day=None,
                                                           schedule=None, course_days=None, course_end_local=None, notes=None)]))
    reply = await diary.plan_from_text("корм 100 г в день", 1, "Анна")
    plan_id = int(reply.buttons[1][1].split(":")[2])
    await diary.decide_plan(plan_id, False, "Анна")
    assert "не задан" in (await diary.show_plan()).text  # отменённый черновик не действует
    await setup_plan(diary, llm, clock)
    shown = (await diary.show_plan()).text
    assert "Корм Монж" in shown and "Без курицы" in shown


async def test_log_feeding_and_duplicate_delivery(diary, llm, clock):
    await setup_plan(diary, llm, clock)
    item_id = await food_item_id(diary)
    llm.parse_results.append(parsed(
        ev("feeding", item="Монж", plan_item_id=item_id, amount_value=120, amount_unit="g", eaten_fraction=1),
        ev("stool", stool_consistency="soft", occurred_at_local="2026-12-10 07:30"),
    ))
    inc = incoming("покормила 120 г монжа, утром в 7:30 стул мягкий", at=clock.now)
    reply = await diary.handle_message(inc)
    assert "Записано (Анна)" in reply.text and "120 г" in reply.text and "мягкий" in reply.text
    assert "вне плана" not in reply.text
    # контекст для модели содержит план и время сообщения
    ctx = llm.contexts[-1]
    assert ctx["plan_items"][0]["id"] == item_id and ctx["message"]["sent_at_local"] == "2026-12-10 18:00"

    assert await diary.handle_message(inc) is None  # повторная доставка того же апдейта
    assert len(await diary.repo.recent_events(10)) == 2


async def test_unknown_amount_is_not_invented(diary, llm, clock):
    llm.parse_results.append(parsed(ev("feeding", item="корм", amount_text="как обычно", eaten_fraction=None)))
    reply = await diary.handle_message(incoming("насыпала корм как обычно", at=clock.now))
    assert "как обычно" in reply.text and "сколько съел — не указано" in reply.text
    [e] = await diary.repo.recent_events(5)
    assert e.amount_value is None and e.eaten_fraction is None and e.eaten_amount is None


async def test_correction_by_reply_records_revision(diary, llm, clock, pool):
    llm.parse_results.append(parsed(ev("feeding", item="корм", amount_value=120, amount_unit="g", eaten_fraction=1)))
    first = await diary.handle_message(incoming("дала 120 г", at=clock.now))
    [e] = await diary.repo.recent_events(5)
    await diary.repo.add_bot_reply(-100, 555, first.source_id)  # так делает bot.send_reply

    llm.parse_results.append(parsed(changes=[EventChange(
        event_id=e.id, action="update",
        event=ev("feeding", item="корм", amount_value=100, amount_unit="g", eaten_fraction=1,
                 occurred_at_local=None))]))
    reply = await diary.handle_message(incoming("не 120, а 100", at=clock.now + timedelta(minutes=5),
                                                author=(2, "Пётр"), reply_to=555))
    assert "Исправлено" in reply.text and "100 г" in reply.text
    ctx = llm.contexts[-1]
    assert ctx["reply_to"]["original_text"] == "дала 120 г" and ctx["reply_to"]["events"][0]["id"] == e.id
    [after] = await diary.repo.recent_events(5)
    assert after.amount_value == 100 and after.edited and after.occurred_at == e.occurred_at
    rev = await pool.fetchrow("SELECT * FROM event_revisions WHERE event_id = $1", e.id)
    assert rev["changed_by_name"] == "Пётр" and rev["before"]["amount_value"] == 120


async def test_change_outside_context_is_rejected(diary, llm, clock):
    llm.parse_results.append(parsed(changes=[EventChange(event_id=9999, action="delete", event=None)]))
    reply = await diary.handle_message(incoming("удали запись", at=clock.now))
    assert "#9999" in reply.text and "не найдена" in reply.text


async def test_edited_message_updates_its_events(diary, llm, clock):
    inc = incoming("две печеньки", at=clock.now)
    llm.parse_results.append(parsed(ev("treat", item="печенье", amount_value=2, amount_unit="pcs", eaten_fraction=1)))
    await diary.handle_message(inc)
    [e] = await diary.repo.recent_events(5)
    inc.text = "ой, ничего не давали"
    llm.parse_results.append(parsed(changes=[EventChange(event_id=e.id, action="delete", event=None)]))
    reply = await diary.handle_edit(inc)
    assert "Удалено" in reply.text
    assert llm.contexts[-1]["edited_message"]["events"][0]["id"] == e.id
    assert await diary.repo.recent_events(5) == []


async def test_future_events_are_not_recorded(diary, llm, clock):
    llm.parse_results.append(parsed(ev("feeding", occurred_at_local="2026-12-10 21:00", source_quote="вечером покормлю")))
    reply = await diary.handle_message(incoming("вечером покормлю", at=clock.now))
    assert "Не записано" in reply.text and "будущем" in reply.text
    assert await diary.repo.recent_events(5) == []


async def test_chit_chat_silent_in_group_answered_in_private(diary, llm, clock):
    llm.parse_results.append(parsed(intent="other"))
    assert await diary.handle_message(incoming("купи хлеба", at=clock.now)) is None
    llm.parse_results.append(parsed(intent="other"))
    reply = await diary.handle_message(incoming("привет", at=clock.now, private=True))
    assert "нет записей" in reply.text


async def test_clarification_is_stored_and_cleared(diary, llm, clock, pool):
    llm.parse_results.append(parsed(ev("treat", item="что-то со стола"), question="Что именно он съел?"))
    first = await diary.handle_message(incoming("стащил что-то со стола", at=clock.now))
    assert "Что именно он съел?" in first.text
    await diary.repo.add_bot_reply(-100, 777, first.source_id)
    [e] = await diary.repo.recent_events(5)

    # следующий автор пишет без reply — открытый вопрос всё равно виден модели
    llm.parse_results.append(parsed(intent="other"))
    await diary.handle_message(incoming("как дела", at=clock.now + timedelta(minutes=1)))
    assert llm.contexts[-1]["open_questions"][0]["question"] == "Что именно он съел?"

    llm.parse_results.append(parsed(changes=[EventChange(event_id=e.id, action="update",
                                                         event=ev("treat", item="кусок сыра", eaten_fraction=1))]))
    await diary.handle_message(incoming("кусок сыра", at=clock.now + timedelta(minutes=2), reply_to=777))
    assert await pool.fetchval("SELECT clarification FROM source_messages WHERE id = $1", first.source_id) is None


async def test_llm_failure_leaves_message_for_redelivery(diary, llm, clock):
    inc = incoming("покормила", at=clock.now)
    llm.parse_results.append(RuntimeError("openai down"))
    reply = await diary.handle_message(inc)
    assert "сервис разбора недоступен" in reply.text
    llm.parse_results.append(parsed(ev("feeding", eaten_fraction=1)))
    reply = await diary.handle_message(inc)  # Telegram доставил апдейт повторно
    assert "Записано" in reply.text


async def test_voice_shows_transcript(diary, llm, clock, pool):
    llm.transcripts.append("Дарвин съел всю миску")
    llm.parse_results.append(parsed(ev("feeding", amount_value=1, amount_unit="миска", eaten_fraction=1)))
    reply = await diary.handle_message(incoming(None, at=clock.now, kind="voice"))
    assert reply.text.startswith("🎙 <i>Дарвин съел всю миску</i>")
    assert await pool.fetchval("SELECT text FROM source_messages WHERE kind = 'voice'") == "Дарвин съел всю миску"


async def test_report_compares_with_plan_and_keeps_gaps(diary, llm, clock):
    await setup_plan(diary, llm, clock)
    item_id = await food_item_id(diary)
    day1 = datetime(2026, 12, 8, 20, 0, tzinfo=TZ)
    llm.parse_results.append(parsed(
        ev("feeding", item="Монж", plan_item_id=item_id, amount_value=120, amount_unit="g", eaten_fraction=1,
           occurred_at_local="2026-12-08 08:00"),
        ev("feeding", item="Монж", plan_item_id=item_id, amount_value=120, amount_unit="g", eaten_fraction=0.5,
           occurred_at_local="2026-12-08 19:00"),
        ev("vomit", details="пена", occurred_at_local="2026-12-08 13:00"),
        ev("treat", item="Сыр", amount_value=10, amount_unit="g", eaten_fraction=1, occurred_at_local="2026-12-08 15:00"),
    ))
    await diary.handle_message(incoming("...", at=day1))
    llm.parse_results.append(parsed(
        ev("feeding", item="Монж", plan_item_id=item_id, eaten_fraction=1, occurred_at_local="2026-12-09 08:00"),
        ev("vomit", present=False, occurred_at_local="2026-12-09 20:00"),
        ev("medication", item="Пробиотик", amount_value=1, amount_unit="pcs", occurred_at_local="2026-12-09 08:00"),
    ))
    await diary.handle_message(incoming("...", at=datetime(2026, 12, 9, 21, 0, tzinfo=TZ), author=(2, "Пётр")))

    reply = await diary.report_command("2026-12-08 2026-12-10")
    from darwin_diary import report as rep_mod

    s, e = (datetime(2026, 12, 8, tzinfo=TZ), datetime(2026, 12, 11, tzinfo=TZ))
    events = await diary.repo.events_between(s, e)
    rep = rep_mod.compute(dog="Дарвин", start=s.date(), end=datetime(2026, 12, 10).date(), tz=TZ, events=events,
                          plans=await diary.repo.plans_for_period(s, e),
                          all_plan_items=await diary.repo.plan_items_by_ids([item_id]), now=clock.now)
    [food] = rep.food
    assert (food.days_in_plan, food.days_complete, food.days_incomplete, food.days_no_records) == (3, 1, 1, 1)
    assert food.avg_actual == 180 and round(food.pct) == 75  # 120 + 60 из плановых 240
    assert rep.edible_unknown_amount == 1
    assert [(n, c) for n, c, _ in rep.off_plan] == [("Сыр", 1)]
    vomit = next(s for s in rep.symptoms if s.category == "vomit")
    assert (vomit.days_present, vomit.days_explicit_absent, vomit.days_no_data) == (1, 1, 1)
    med = rep.medications[0]
    assert med.given == 1 and med.planned_times_per_day == 1 and med.days_in_plan == 3

    assert "75% плана" in reply.text and "нет данных за 1 дн." in reply.text
    html = reply.document.data.decode()
    assert "Хронология" in html and "Нет записей" in html and "Пётр" in html and "пена" in html
    assert "Резюме по данным." in html
    assert llm.report_facts and llm.report_facts[-1]["кормлений_и_лакомств_без_количества"] == 1


async def test_report_intent_from_free_text(diary, llm, clock):
    llm.parse_results.append(parsed(intent="report", report_from="2026-12-04", report_to="2026-12-10"))
    reply = await diary.handle_message(incoming("покажи отчёт за неделю", at=clock.now))
    assert "04.12.2026 – 10.12.2026 (7 дн.)" in reply.text and reply.document is not None
    assert "План питания не задан" in reply.text


async def test_delete_command_and_today(diary, llm, clock):
    llm.parse_results.append(parsed(ev("feeding", item="корм", amount_value=100, amount_unit="g", eaten_fraction=1)))
    await diary.handle_message(incoming("покормил 100", at=clock.now, author=(2, "Пётр")))
    today = (await diary.today()).text
    assert "Пётр" in today and "100 г" in today
    [e] = await diary.repo.recent_events(5)
    assert "Удалено" in (await diary.delete(e.id, 1, "Анна")).text
    assert "не найдена" in (await diary.delete(e.id, 1, "Анна")).text
    assert "Записей за сегодня нет" in (await diary.today()).text


class FakeOpenAIError(Exception):
    """Повторяет атрибуты исключений SDK OpenAI, по которым определяется причина."""

    def __init__(self, status_code: int, code: str | None, message: str):
        super().__init__(f"Error code: {status_code} - {message}")
        self.status_code = status_code
        self.code = code


NO_CREDITS = FakeOpenAIError(429, "insufficient_quota", "You have no credits remaining.")


async def test_no_credits_is_explained_everywhere(diary, llm, clock, pool):
    llm.parse_results.append(NO_CREDITS)
    inc = incoming("покормила", at=clock.now)
    reply = await diary.handle_message(inc)
    assert "закончились средства" in reply.text and "Billing" in reply.text and reply.error_kind == "quota"
    assert await pool.fetchval("SELECT processed_at FROM source_messages") is None  # повторная доставка обработает

    async def plan_fails(ctx):
        raise NO_CREDITS
    llm.parse_plan = plan_fails
    reply = await diary.plan_from_text("корм 80 г в день", 1, "Маша")
    assert reply.text.startswith("⚠️ Не получилось разобрать план: на счёте OpenAI API закончились средства")

    async def transcribe_fails(data, filename):
        raise FakeOpenAIError(401, "invalid_api_key", "Incorrect API key")
    llm.transcribe = transcribe_fails
    reply = await diary.handle_message(incoming(None, at=clock.now, kind="voice"))
    assert "ключ OpenAI недействителен" in reply.text


async def test_other_errors_keep_generic_text(diary, llm, clock):
    llm.parse_results.append(FakeOpenAIError(429, "rate_limit_exceeded", "Rate limit reached"))
    assert "повторите через минуту" in (await diary.handle_message(incoming("а", at=clock.now))).text
    llm.parse_results.append(TimeoutError("timeout"))
    assert "сервис разбора недоступен" in (await diary.handle_message(incoming("б", at=clock.now))).text
