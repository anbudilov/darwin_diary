from __future__ import annotations

from html import escape

from .models import Event, PlanItem, PlanVersion

CATEGORY_RU = {
    "feeding": "кормление",
    "treat": "лакомство",
    "water": "вода",
    "stool": "стул",
    "gas": "газы",
    "vomit": "рвота",
    "appetite": "аппетит",
    "behavior": "поведение/самочувствие",
    "medication": "лекарство/добавка",
    "other": "другое",
}
STOOL_RU = {"liquid": "жидкий", "soft": "мягкий", "formed": "оформленный", "hard": "твёрдый"}
APPETITE_RU = {"none": "отказ от еды", "reduced": "снижен", "normal": "обычный", "increased": "повышен"}
UNIT_RU = {"g": "г", "ml": "мл", "pcs": "шт", "mg": "мг"}
PLAN_KIND_RU = {
    "food": "корм", "treat": "лакомства", "medication": "лекарство",
    "supplement": "добавка", "restriction": "ограничение",
}


def num(v: float) -> str:
    return f"{v:.1f}".rstrip("0").rstrip(".") if v != int(v) else str(int(v))


def amount(value: float | None, unit: str | None) -> str | None:
    if value is None:
        return None
    return f"{num(value)} {UNIT_RU.get(unit or '', unit or '')}".strip()


def fraction_text(f: float | None, category: str) -> str | None:
    if category not in ("feeding", "treat"):
        return None
    if f is None:
        return "сколько съел — не указано"
    if f >= 1:
        return "съел всё"
    if f <= 0:
        return "не ел"
    return f"съел ~{round(f * 100)}%"


def describe(e: Event) -> str:
    """Человекочитаемое описание события (plain text, без HTML)."""
    head = CATEGORY_RU.get(e.category, e.category)
    if not e.present:
        neg = "не было" if e.category in ("stool", "gas", "vomit") else "нет / не давали"
        parts = [neg]
        if e.item:
            parts.insert(0, e.item)
        if e.details:
            parts.append(e.details)
        return f"{head}: " + ", ".join(parts)
    parts: list[str] = []
    if e.item:
        parts.append(e.item)
    a = amount(e.amount_value, e.amount_unit)
    if a:
        parts.append(a)
    elif e.amount_text:
        parts.append(e.amount_text)
    elif e.category in ("feeding", "treat", "water", "medication"):
        parts.append("количество не указано")
    ft = fraction_text(e.eaten_fraction, e.category)
    if ft:
        parts.append(ft)
    if e.stool_consistency:
        parts.append(STOOL_RU[e.stool_consistency])
    if e.appetite_level:
        parts.append(APPETITE_RU[e.appetite_level])
    if e.details:
        parts.append(e.details)
    if e.category in ("feeding", "treat") and e.plan_item_id is None:
        parts.append("вне плана")
    return f"{head}: " + (", ".join(parts) if parts else "отмечено")


def plan_item_line(it: PlanItem) -> str:
    parts = [f"{PLAN_KIND_RU.get(it.kind, it.kind)}: {it.name}"]
    a = amount(it.amount_value, it.amount_unit)
    if a:
        parts.append(f"{a} {'в день' if it.per == 'day' else 'за раз' if it.per == 'serving' else ''}".strip())
    if it.times_per_day:
        parts.append(f"{it.times_per_day} р/день")
    daily = it.daily_amount
    if daily is not None and it.per == "serving" and it.times_per_day:
        parts.append(f"итого {amount(daily, it.amount_unit)}/день")
    if it.schedule:
        parts.append(f"время: {it.schedule}")
    if it.course_end:
        parts.append(f"курс до {it.course_end:%d.%m.%Y} включительно")
    if it.notes:
        parts.append(it.notes)
    return ", ".join(parts)


def plan_html(plan: PlanVersion, tz, title: str) -> str:
    lines = [f"<b>{escape(title)}</b>", f"Действует с {plan.valid_from.astimezone(tz):%d.%m.%Y %H:%M}"]
    for it in plan.items:
        lines.append(f"• {escape(plan_item_line(it))}")
    if plan.general_notes:
        lines.append(f"Примечания: {escape(plan.general_notes)}")
    return "\n".join(lines)
