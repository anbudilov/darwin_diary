from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from html import escape
from typing import Any
from zoneinfo import ZoneInfo

from . import fmt
from .models import MEDS, SYMPTOMS, Event, PlanItem, PlanVersion
from .timeutil import day_start, days


WEEKDAYS_RU = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def _norm(s: str | None) -> str:
    return " ".join((s or "").lower().replace("ё", "е").split())


@dataclass
class FoodComparison:
    name: str
    unit: str | None
    planned_daily: float | None
    planned_times: int | None
    days_in_plan: int = 0
    days_complete: int = 0  # есть кормления по пункту и у всех известно съеденное количество
    days_incomplete: int = 0  # есть кормления, но хотя бы у одного количество неизвестно
    days_no_records: int = 0
    actual_complete_sum: float = 0.0
    feedings: int = 0

    @property
    def avg_actual(self) -> float | None:
        return self.actual_complete_sum / self.days_complete if self.days_complete else None

    @property
    def pct(self) -> float | None:
        avg = self.avg_actual
        if avg is None or not self.planned_daily:
            return None
        return avg / self.planned_daily * 100


@dataclass
class SymptomStat:
    category: str
    events: int = 0
    days_present: int = 0
    days_explicit_absent: int = 0
    days_no_data: int = 0
    distribution: Counter = field(default_factory=Counter)


@dataclass
class MedicationStat:
    name: str
    in_plan: bool = False
    dose: str | None = None  # плановая разовая доза, текстом
    planned_times_per_day: int | None = None
    course_end: date | None = None
    days_in_plan: int = 0
    planned_doses: int = 0  # сумма приёмов по плану (по дням, где известна кратность)
    given: int = 0
    explicitly_missed: int = 0
    unknown_dose: int = 0
    dose_differs: int = 0
    days_fewer_recorded: int = 0  # дни, где записано меньше приёмов, чем по плану


@dataclass
class Report:
    dog: str
    start: date
    end: date
    tz: ZoneInfo
    generated_at: datetime
    events: list[Event]
    plans: list[PlanVersion]
    day_list: list[date]
    days_with_records: int
    feedings: int
    refusals: int
    edible_unknown_amount: int
    food: list[FoodComparison]
    off_plan: list[tuple[str, int, str]]  # (что, сколько раз, известные количества)
    treats: list[tuple[str, int, str]]
    symptoms: list[SymptomStat]
    medications: list[MedicationStat]
    plan_change_days: list[date]

    @property
    def n_days(self) -> int:
        return len(self.day_list)


def _plan_for_day(plans: list[PlanVersion], d: date, tz: ZoneInfo) -> tuple[PlanVersion | None, bool]:
    start, end = day_start(d, tz), day_start(d + timedelta(days=1), tz)
    current = None
    for p in plans:  # plans отсортированы по valid_from
        if p.valid_from <= start:
            current = p
    changed = any(start < p.valid_from < end for p in plans)
    return current, changed


def _matches(e: Event, item: PlanItem, all_items: dict[int, PlanItem]) -> bool:
    if e.plan_item_id is None:
        return False
    if e.plan_item_id == item.id:
        return True
    linked = all_items.get(e.plan_item_id)
    return linked is not None and _norm(linked.name) == _norm(item.name)


def med_key(e: Event, all_items: dict[int, PlanItem]) -> str:
    """Ключ лекарства: по связанному пункту плана (переживает смену версий плана), иначе по названию."""
    linked = all_items.get(e.plan_item_id) if e.plan_item_id is not None else None
    return _norm(linked.name if linked else e.item) or "(не указано)"


def plan_progress(plan: PlanVersion | None, today_events: list[Event], all_items: dict[int, PlanItem],
                  d: date, tz: ZoneInfo) -> list[str]:
    """Что по плану на день уже отмечено: кормления и приёмы лекарств с авторами."""
    if plan is None:
        return []
    lines = []
    for it in plan.items:
        if it.kind == "food" and it.times_per_day:
            done = [e for e in today_events if e.category == "feeding" and e.present and _matches(e, it, all_items)]
            lines.append(_progress_line(f"{it.name} (кормления)", done, it.times_per_day, tz))
        elif it.kind in MEDS and it.active_on(d):
            key = _norm(it.name)
            evs = [e for e in today_events if e.category == "medication" and med_key(e, all_items) == key]
            done = [e for e in evs if e.present]
            missed = [e for e in evs if not e.present]
            dose = fmt.amount(it.amount_value, it.amount_unit)
            line = _progress_line(f"{it.name}{f' {dose}' if dose else ''}", done, it.times_per_day, tz)
            if missed:
                line += f"; отмечено «не дали»: {len(missed)}"
            lines.append(line)
    return lines


def _progress_line(title: str, done: list[Event], planned: int | None, tz: ZoneInfo) -> str:
    who = ", ".join(f"{e.occurred_at.astimezone(tz):%H:%M} {e.author_name}" for e in done)
    count = f"{len(done)} из {planned}" if planned else f"{len(done)}"
    mark = " ✅" if planned and len(done) >= planned else ""
    return f"{title}: {count}{mark}" + (f" ({who})" if who else "")


def _amounts_text(evs: list[Event]) -> str:
    sums: dict[str | None, float] = defaultdict(float)
    unknown = 0
    for e in evs:
        if e.eaten_amount is None:
            unknown += 1
        else:
            sums[e.amount_unit] += e.eaten_amount
    parts = [fmt.amount(v, u) or "" for u, v in sums.items()]
    if unknown:
        parts.append(f"{unknown} раз без количества")
    return ", ".join(p for p in parts if p)


def compute(
    *, dog: str, start: date, end: date, tz: ZoneInfo, events: list[Event], plans: list[PlanVersion],
    all_plan_items: dict[int, PlanItem], now: datetime,
) -> Report:
    day_list = days(start, end)
    by_day: dict[date, list[Event]] = defaultdict(list)
    for e in events:
        by_day[e.occurred_at.astimezone(tz).date()].append(e)

    feeding_evs = [e for e in events if e.category == "feeding" and e.present]
    edible = [e for e in events if e.category in ("feeding", "treat") and e.present]

    # --- сравнение с планом по кормам ---
    food: dict[str, FoodComparison] = {}
    plan_change_days: list[date] = []
    off_plan: dict[str, list[Event]] = defaultdict(list)
    for d in day_list:
        plan, changed = _plan_for_day(plans, d, tz)
        if changed:
            plan_change_days.append(d)
        day_edible = [e for e in by_day.get(d, []) if e.category in ("feeding", "treat") and e.present]
        plan_items = plan.items if plan else []
        for e in day_edible:
            if not any(_matches(e, it, all_plan_items) for it in plan_items if it.kind in ("food", "treat")):
                off_plan[_norm(e.item) or "(не указано)"].append(e)
        if plan is None or changed:
            continue
        for it in plan_items:
            if it.kind != "food":
                continue
            key = _norm(it.name)
            fc = food.setdefault(
                key,
                FoodComparison(name=it.name, unit=it.amount_unit, planned_daily=it.daily_amount,
                               planned_times=it.times_per_day),
            )
            fc.days_in_plan += 1
            matched = [e for e in day_edible if e.category == "feeding" and _matches(e, it, all_plan_items)]
            fc.feedings += len(matched)
            if not matched:
                fc.days_no_records += 1
            elif all(e.eaten_amount is not None and e.amount_unit == it.amount_unit for e in matched):
                fc.days_complete += 1
                fc.actual_complete_sum += sum(e.eaten_amount for e in matched)  # type: ignore[misc]
            else:
                fc.days_incomplete += 1

    treats_by_item: dict[str, list[Event]] = defaultdict(list)
    for e in edible:
        if e.category == "treat":
            treats_by_item[_norm(e.item) or "(не указано)"].append(e)

    # --- симптомы ---
    symptoms = []
    for cat in SYMPTOMS:
        st = SymptomStat(category=cat)
        for d in day_list:
            evs = [e for e in by_day.get(d, []) if e.category == cat]
            present = [e for e in evs if e.present]
            st.events += len(present)
            if present:
                st.days_present += 1
            elif evs:
                st.days_explicit_absent += 1
            else:
                st.days_no_data += 1
            for e in present:
                if cat == "stool" and e.stool_consistency:
                    st.distribution[fmt.STOOL_RU[e.stool_consistency]] += 1
                elif cat == "appetite" and e.appetite_level:
                    st.distribution[fmt.APPETITE_RU[e.appetite_level]] += 1
        symptoms.append(st)

    # --- лекарства и добавки ---
    meds: dict[str, MedicationStat] = {}
    for d in day_list:
        plan, changed = _plan_for_day(plans, d, tz)
        active = {} if plan is None or changed else {
            _norm(it.name): it for it in plan.items if it.kind in MEDS and it.active_on(d)
        }
        day_meds = [e for e in by_day.get(d, []) if e.category == "medication"]
        given_by_key: Counter = Counter()
        for e in day_meds:
            key = med_key(e, all_plan_items)
            it = active.get(key)
            ms = meds.setdefault(key, MedicationStat(name=it.name if it else (e.item or "(не указано)")))
            if not e.present:
                ms.explicitly_missed += 1
                continue
            ms.given += 1
            given_by_key[key] += 1
            if e.amount_value is None:
                ms.unknown_dose += 1
            elif it is not None and it.amount_value is not None and it.per != "day" and (
                e.amount_unit != it.amount_unit or abs(e.amount_value - it.amount_value) > 1e-9
            ):
                ms.dose_differs += 1
        for key, it in active.items():
            ms = meds.setdefault(key, MedicationStat(name=it.name))
            ms.in_plan = True
            ms.dose = fmt.amount(it.amount_value, it.amount_unit) if it.per != "day" else None
            ms.planned_times_per_day = it.times_per_day
            ms.course_end = it.course_end
            ms.days_in_plan += 1
            if it.times_per_day:
                ms.planned_doses += it.times_per_day
                if given_by_key[key] < it.times_per_day:
                    ms.days_fewer_recorded += 1

    def grouped(src: dict[str, list[Event]]) -> list[tuple[str, int, str]]:
        rows = [((evs[0].item or k), len(evs), _amounts_text(evs)) for k, evs in src.items()]
        return sorted(rows, key=lambda r: -r[1])

    return Report(
        dog=dog, start=start, end=end, tz=tz, generated_at=now, events=events, plans=plans, day_list=day_list,
        days_with_records=sum(1 for d in day_list if by_day.get(d)),
        feedings=len(feeding_evs),
        refusals=sum(1 for e in feeding_evs if e.eaten_fraction == 0),
        edible_unknown_amount=sum(1 for e in edible if e.eaten_amount is None),
        food=list(food.values()),
        off_plan=grouped(off_plan),
        treats=grouped(treats_by_item),
        symptoms=symptoms,
        medications=list(meds.values()),
        plan_change_days=plan_change_days,
    )


# ---------- текстовые формулировки ----------


def _period(r: Report) -> str:
    if r.start == r.end:
        return f"{r.start:%d.%m.%Y}"
    return f"{r.start:%d.%m.%Y} – {r.end:%d.%m.%Y} ({r.n_days} дн.)"


def _food_line(fc: FoodComparison) -> str:
    plan_part = (
        f"план {fmt.amount(fc.planned_daily, fc.unit)}/день" if fc.planned_daily is not None
        else "норма в плане не указана"
    )
    if fc.planned_times:
        plan_part += f", {fc.planned_times} р/день"
    if fc.days_complete:
        actual = f"в {fc.days_complete} дн. с полными данными в среднем {fmt.amount(fc.avg_actual, fc.unit)}/день"
        if fc.pct is not None:
            actual += f" ({round(fc.pct)}% плана)"
    else:
        actual = "дней с полными данными о количестве нет"
    gaps = []
    if fc.days_incomplete:
        gaps.append(f"{fc.days_incomplete} дн. с кормлениями без количества")
    if fc.days_no_records:
        gaps.append(f"{fc.days_no_records} дн. без записей о кормлении этим кормом")
    gap_text = f"; {', '.join(gaps)}" if gaps else ""
    return f"{fc.name}: {plan_part}; {actual}{gap_text}"


def _symptom_line(st: SymptomStat, n_days: int) -> str:
    name = fmt.CATEGORY_RU[st.category]
    parts = []
    if st.events:
        parts.append(f"отмечено {st.events} раз в {st.days_present} из {n_days} дн.")
    else:
        parts.append("не отмечено ни разу")
    if st.distribution:
        parts.append(", ".join(f"{k} — {v}" for k, v in st.distribution.most_common()))
    if st.days_explicit_absent:
        parts.append(f"явно «не было» в {st.days_explicit_absent} дн.")
    if st.days_no_data:
        parts.append(f"нет данных за {st.days_no_data} дн.")
    return f"{name.capitalize()}: " + "; ".join(parts)


def _med_line(ms: MedicationStat) -> str:
    if not ms.in_plan:
        line = f"{ms.name} (не в плане): дано {ms.given} раз"
        if ms.explicitly_missed:
            line += f", отмечено «не дали» {ms.explicitly_missed}"
        return line
    plan_bits = [b for b in (ms.dose, f"{ms.planned_times_per_day} р/день" if ms.planned_times_per_day else None) if b]
    if ms.course_end:
        plan_bits.append(f"курс до {ms.course_end:%d.%m}")
    head = f"{ms.name}" + (f" (по плану {', '.join(plan_bits)})" if plan_bits else "")
    if ms.planned_doses:
        parts = [f"записано {ms.given} приёмов из {ms.planned_doses} запланированных за {ms.days_in_plan} дн."]
    else:
        parts = [f"записано {ms.given} приёмов за {ms.days_in_plan} дн. в плане"]
    if ms.days_fewer_recorded:
        parts.append(f"в {ms.days_fewer_recorded} дн. записано меньше приёмов, чем по плану")
    if ms.explicitly_missed:
        parts.append(f"явно пропущено {ms.explicitly_missed}")
    if ms.dose_differs:
        parts.append(f"доза отличалась от плановой {ms.dose_differs} раз")
    if ms.unknown_dose:
        parts.append(f"без указания дозы {ms.unknown_dose}")
    return f"{head}: " + "; ".join(parts)


DISCLAIMER = (
    "Дневник отражает только то, что записали хозяева. Отсутствие записи о симптоме не означает, что его не было; "
    "неизвестное количество не считается нулём. Отчёт не является диагнозом."
)


def facts(r: Report) -> dict[str, Any]:
    """Компактные факты для LLM-резюме — только посчитанное кодом."""
    notable = [
        f"{e.occurred_at.astimezone(r.tz):%d.%m %H:%M} {fmt.describe(e)}"
        for e in r.events
        if e.category in ("vomit", "behavior", "appetite", "stool", "gas") and (e.details or not e.present)
    ][:40]
    return {
        "собака": r.dog,
        "период": _period(r),
        "дней_в_периоде": r.n_days,
        "дней_с_любыми_записями": r.days_with_records,
        "кормлений": r.feedings,
        "отказов_от_еды": r.refusals,
        "кормлений_и_лакомств_без_количества": r.edible_unknown_amount,
        "сравнение_с_планом": [_food_line(f) for f in r.food] or "план не задан или менялся",
        "вне_плана": [f"{n}: {c} раз ({a})" for n, c, a in r.off_plan],
        "лакомства": [f"{n}: {c} раз ({a})" for n, c, a in r.treats],
        "симптомы": [_symptom_line(s, r.n_days) for s in r.symptoms],
        "лекарства": [_med_line(m) for m in r.medications],
        "заметные_записи": notable,
    }


def chat_summary(r: Report) -> str:
    lines = [
        f"<b>📋 {escape(r.dog)}: {escape(_period(r))}</b>",
        f"Записей: {len(r.events)}; дней с записями: {r.days_with_records} из {r.n_days}.",
        f"Кормлений: {r.feedings} (отказов: {r.refusals}); без указания количества (с лакомствами): "
        f"{r.edible_unknown_amount}.",
    ]
    if r.food:
        lines.append("<b>План vs факт</b>")
        lines += [f"• {escape(_food_line(f))}" for f in r.food]
    elif not r.plans:
        lines.append("План питания не задан — сравнение невозможно (/plan).")
    if r.off_plan:
        lines.append("<b>Вне плана</b>: " + escape("; ".join(f"{n} ×{c}" for n, c, _ in r.off_plan)))
    lines.append("<b>Наблюдения</b>")
    lines += [f"• {escape(_symptom_line(s, r.n_days))}" for s in r.symptoms]
    if r.medications:
        lines.append("<b>Лекарства и добавки</b>")
        lines += [f"• {escape(_med_line(m))}" for m in r.medications]
    lines.append(f"<i>{escape(DISCLAIMER)}</i>")
    return "\n".join(lines)


_CSS = """
body{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;max-width:900px;margin:24px auto;padding:0 16px;color:#222}
h1{font-size:22px}h2{font-size:17px;margin-top:28px;border-bottom:1px solid #ddd;padding-bottom:4px}
table{border-collapse:collapse;width:100%;font-size:13px}td,th{border:1px solid #ddd;padding:4px 6px;vertical-align:top;text-align:left}
th{background:#f5f5f5}.muted{color:#777}.day{background:#fafafa;font-weight:600}.note{font-size:12px;color:#555}
@media print{body{margin:0}h2{page-break-after:avoid}tr{page-break-inside:avoid}}
"""


def render_html(r: Report, summary: str | None) -> str:
    e_ = escape
    out = [
        "<!doctype html><html lang='ru'><head><meta charset='utf-8'>",
        f"<title>Дневник: {e_(r.dog)}, {e_(_period(r))}</title><style>{_CSS}</style></head><body>",
        f"<h1>Дневник питания и самочувствия: {e_(r.dog)}</h1>",
        f"<p>Период: <b>{e_(_period(r))}</b>. Сформирован {r.generated_at.astimezone(r.tz):%d.%m.%Y %H:%M} "
        f"({e_(str(r.tz))}).</p>",
        f"<p class='note'>{e_(DISCLAIMER)}</p>",
    ]
    if summary:
        out += ["<h2>Краткое резюме</h2>", f"<p>{e_(summary)}</p>",
                "<p class='note'>Резюме сформулировано языковой моделью по посчитанным ниже данным.</p>"]

    out.append("<h2>Показатели</h2><ul>")
    out.append(f"<li>Записей: {len(r.events)}; дней с записями: {r.days_with_records} из {r.n_days}</li>")
    out.append(f"<li>Кормлений: {r.feedings}; отказов от еды: {r.refusals}; кормлений и лакомств без количества: "
               f"{r.edible_unknown_amount}</li>")
    out.append("</ul>")

    out.append("<h2>План питания в периоде</h2>")
    if not r.plans:
        out.append("<p>План не задан.</p>")
    for p in r.plans:
        out.append(f"<p><b>С {p.valid_from.astimezone(r.tz):%d.%m.%Y %H:%M}</b> (внесён: {e_(p.created_by_name)})</p><ul>")
        out += [f"<li>{e_(fmt.plan_item_line(it))}</li>" for it in p.items]
        if p.general_notes:
            out.append(f"<li>Примечания: {e_(p.general_notes)}</li>")
        out.append("</ul>")
    if r.plan_change_days:
        out.append("<p class='note'>План менялся в дни: " + ", ".join(f"{d:%d.%m}" for d in r.plan_change_days)
                   + " — эти дни не участвуют в сравнении с планом.</p>")

    out.append("<h2>Сравнение с планом</h2>")
    if r.food:
        out.append("<ul>" + "".join(f"<li>{e_(_food_line(f))}</li>" for f in r.food) + "</ul>")
    else:
        out.append("<p>Нет данных для сравнения (план не задан, в нём нет кормов или он менялся).</p>")

    def table(title: str, rows: list[tuple[str, int, str]]) -> None:
        out.append(f"<h2>{title}</h2>")
        if not rows:
            out.append("<p class='muted'>Записей нет.</p>")
            return
        out.append("<table><tr><th>Что</th><th>Раз</th><th>Количество</th></tr>")
        out.extend(f"<tr><td>{e_(n)}</td><td>{c}</td><td>{e_(a)}</td></tr>" for n, c, a in rows)
        out.append("</table>")

    table("Съеденное вне плана", r.off_plan)
    table("Лакомства", r.treats)

    out.append("<h2>Наблюдения</h2><ul>")
    out += [f"<li>{e_(_symptom_line(s, r.n_days))}</li>" for s in r.symptoms]
    out.append("</ul>")
    if r.medications:
        out.append("<h2>Лекарства и добавки</h2><ul>")
        out += [f"<li>{e_(_med_line(m))}</li>" for m in r.medications]
        out.append("</ul>")

    out.append("<h2>Хронология</h2><table><tr><th>Время</th><th>Событие</th><th>Кто</th><th>Исходная запись</th></tr>")
    by_day: dict[date, list[Event]] = defaultdict(list)
    for ev in r.events:
        by_day[ev.occurred_at.astimezone(r.tz).date()].append(ev)
    for d in r.day_list:
        out.append(f"<tr class='day'><td colspan='4'>{d:%d.%m.%Y}, {WEEKDAYS_RU[d.weekday()]}</td></tr>")
        if not by_day.get(d):
            out.append("<tr><td colspan='4' class='muted'>Нет записей</td></tr>")
        for ev in by_day.get(d, []):
            t = ev.occurred_at.astimezone(r.tz).strftime("%H:%M")
            if ev.time_approximate:
                t = "~" + t
            mark = " <span class='muted'>(исправлено)</span>" if ev.edited else ""
            out.append(
                f"<tr><td>{t}</td><td>{e_(fmt.describe(ev))}{mark} <span class='muted'>#{ev.id}</span></td>"
                f"<td>{e_(ev.author_name)}</td><td class='note'>{e_(ev.source_quote or '')}</td></tr>"
            )
    out.append("</table></body></html>")
    return "\n".join(out)
