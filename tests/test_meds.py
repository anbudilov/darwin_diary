from __future__ import annotations

from datetime import date, datetime

from darwin_diary import report as rep_mod
from darwin_diary.models import PlanDraft, PlanItemDraft
from darwin_diary.timeutil import period_bounds

from .conftest import TZ, ev, incoming, parsed


def item(kind, name, amount=None, unit=None, per=None, times=None, course_days=None, course_end=None):
    return PlanItemDraft(kind=kind, name=name, amount_value=amount, amount_unit=unit, per=per, times_per_day=times,
                         schedule=None, course_days=course_days, course_end_local=course_end, notes=None)


async def make_plan(diary, llm, valid_from, *items):
    llm.plan_results.append(PlanDraft(valid_from_local=valid_from, general_notes=None, clarification_question=None,
                                      items=list(items)))
    reply = await diary.plan_from_text("план", 1, "Анна")
    await diary.decide_plan(int(reply.buttons[0][1].split(":")[2]), True, "Анна")
    return reply.text


async def med_stats(diary, start, end):
    s, e = period_bounds(start, end, TZ)
    events = await diary.repo.events_between(s, e)
    items = await diary.repo.plan_items_by_ids([x.plan_item_id for x in events if x.plan_item_id])
    r = rep_mod.compute(dog="Дарвин", start=start, end=end, tz=TZ, events=events,
                        plans=await diary.repo.plans_for_period(s, e), all_plan_items=items, now=diary.clock())
    return {m.name: m for m in r.medications}, r


async def test_course_days_are_counted_by_code(diary, llm, clock):
    text = await make_plan(diary, llm, "2026-12-08",
                           item("medication", "Пробиотик", 1, "шт", "serving", 1, course_days=2))
    assert "курс до 09.12.2026 включительно" in text  # 08.12 + 2 дня - 1, посчитано кодом
    plan = await diary.repo.plan_at(clock.now)
    assert plan.items[0].course_end == date(2026, 12, 9)
    meds, _ = await med_stats(diary, date(2026, 12, 8), date(2026, 12, 10))
    assert meds["Пробиотик"].days_in_plan == 2 and meds["Пробиотик"].planned_doses == 2  # 10.12 курс уже кончился


async def test_doses_misses_and_off_plan_meds(diary, llm, clock):
    await make_plan(diary, llm, "2026-12-08",
                    item("medication", "Пробиотик", 1, "шт", "serving", 2),
                    item("food", "Корм", 120, "g", "serving", 2))
    plan = await diary.repo.plan_at(clock.now)
    probiotic = next(i.id for i in plan.items if i.name == "Пробиотик")
    llm.parse_results.append(parsed(
        # связь с пунктом плана по id важнее названия, которое сказали
        ev("medication", item="таблетка для живота", plan_item_id=probiotic, amount_value=1, amount_unit="pcs",
           occurred_at_local="2026-12-08 08:00"),
        ev("medication", item="Пробиотик", plan_item_id=probiotic, amount_value=2, amount_unit="шт",
           occurred_at_local="2026-12-08 20:00"),
        ev("medication", item="Пробиотик", plan_item_id=probiotic, occurred_at_local="2026-12-09 08:00"),
        ev("medication", item="Пробиотик", plan_item_id=probiotic, present=False,
           occurred_at_local="2026-12-09 20:00"),
        ev("medication", item="Смекта", amount_value=5, amount_unit="ml", occurred_at_local="2026-12-09 13:00"),
    ))
    await diary.handle_message(incoming("...", at=datetime(2026, 12, 9, 21, 0, tzinfo=TZ)))

    meds, r = await med_stats(diary, date(2026, 12, 8), date(2026, 12, 9))
    p = meds["Пробиотик"]
    assert (p.given, p.planned_doses, p.days_fewer_recorded, p.explicitly_missed, p.dose_differs, p.unknown_dose) == (
        3, 4, 1, 1, 1, 1)
    smecta = meds["Смекта"]
    assert not smecta.in_plan and smecta.given == 1
    summary = rep_mod.chat_summary(r)
    assert "записано 3 приёмов из 4 запланированных" in summary and "доза отличалась от плановой 1 раз" in summary
    assert "Смекта (не в плане): дано 1 раз" in summary


async def test_today_shows_who_gave_meds_and_fed(diary, llm, clock):
    await make_plan(diary, llm, "2026-12-01",
                    item("medication", "Пробиотик", 1, "шт", "serving", 1),
                    item("food", "Корм", 120, "g", "serving", 2))
    plan = await diary.repo.plan_at(clock.now)
    ids = {i.name: i.id for i in plan.items}
    llm.parse_results.append(parsed(
        ev("medication", item="Пробиотик", plan_item_id=ids["Пробиотик"], amount_value=1, amount_unit="pcs",
           occurred_at_local="2026-12-10 08:05"),
        ev("feeding", item="Корм", plan_item_id=ids["Корм"], amount_value=120, amount_unit="g", eaten_fraction=1,
           occurred_at_local="2026-12-10 08:00"),
    ))
    await diary.handle_message(incoming("...", at=clock.now, author=(2, "Пётр")))
    text = (await diary.today()).text
    assert "Пробиотик 1 шт: 1 из 1 ✅ (08:05 Пётр)" in text
    assert "Корм (кормления): 1 из 2 (08:00 Пётр)" in text
