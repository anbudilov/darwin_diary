from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from .timeutil import parse_local

Category = Literal[
    "feeding", "treat", "water", "stool", "gas", "vomit", "appetite", "behavior", "medication", "other"
]
StoolConsistency = Literal["liquid", "soft", "formed", "hard"]
AppetiteLevel = Literal["none", "reduced", "normal", "increased"]
PlanItemKind = Literal["food", "treat", "medication", "supplement", "restriction"]

EDIBLE = ("feeding", "treat")
MEDS = ("medication", "supplement")
SYMPTOMS = ("stool", "gas", "vomit", "appetite", "behavior")


# ---------- Схемы ответов модели (единый источник для JSON Schema и валидации) ----------


class EventDraft(BaseModel):
    category: Category
    occurred_at_local: str | None
    time_approximate: bool
    present: bool
    item: str | None
    plan_item_id: int | None
    amount_value: float | None
    amount_unit: str | None
    amount_text: str | None
    eaten_fraction: float | None
    stool_consistency: StoolConsistency | None
    appetite_level: AppetiteLevel | None
    details: str | None
    source_quote: str


class EventChange(BaseModel):
    event_id: int
    action: Literal["update", "delete"]
    event: EventDraft | None


class ReminderDraft(BaseModel):
    item: str
    due_local: str | None
    in_days: int | None
    in_months: int | None
    base_local: str | None
    note: str | None


class ParseResult(BaseModel):
    intent: Literal["diary", "report", "plan", "other"]
    new_events: list[EventDraft]
    changes: list[EventChange]
    reminders: list[ReminderDraft]
    fulfilled_reminder_ids: list[int]
    clarification_question: str | None
    report_from: str | None
    report_to: str | None


class PlanItemDraft(BaseModel):
    kind: PlanItemKind
    name: str
    amount_value: float | None
    amount_unit: str | None
    per: Literal["serving", "day"] | None
    times_per_day: int | None
    schedule: str | None
    course_days: int | None
    course_end_local: str | None
    notes: str | None


class PlanDraft(BaseModel):
    valid_from_local: str | None
    general_notes: str | None
    items: list[PlanItemDraft]
    clarification_question: str | None


class ReportSummary(BaseModel):
    summary: str


def strict_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """JSON Schema из pydantic-модели в форме, которую принимает strict structured output."""
    schema = copy.deepcopy(model.model_json_schema())

    def fix(node: Any) -> None:
        if isinstance(node, dict):
            node.pop("title", None)
            node.pop("default", None)
            if node.get("type") == "object" and "properties" in node:
                node["additionalProperties"] = False
                node["required"] = list(node["properties"].keys())
            for v in node.values():
                fix(v)
        elif isinstance(node, list):
            for v in node:
                fix(v)

    fix(schema)
    return schema


# ---------- Доменные объекты ----------


@dataclass
class Event:
    id: int
    source_message_id: int
    author_id: int
    author_name: str
    category: str
    occurred_at: datetime
    time_approximate: bool
    present: bool
    item: str | None
    plan_item_id: int | None
    amount_value: float | None
    amount_unit: str | None
    amount_text: str | None
    eaten_fraction: float | None
    stool_consistency: str | None
    appetite_level: str | None
    details: str | None
    source_quote: str | None
    edited: bool = False

    @property
    def eaten_amount(self) -> float | None:
        """Съеденное количество; None, если его нельзя посчитать без догадок."""
        if self.amount_value is None or self.eaten_fraction is None:
            return None
        return self.amount_value * self.eaten_fraction


@dataclass
class PlanItem:
    id: int
    kind: str
    name: str
    amount_value: float | None
    amount_unit: str | None
    per: str | None
    times_per_day: int | None
    schedule: str | None
    notes: str | None
    course_end: date | None = None

    def active_on(self, d: date) -> bool:
        return self.course_end is None or d <= self.course_end

    @property
    def daily_amount(self) -> float | None:
        if self.amount_value is None:
            return None
        if self.per == "day":
            return self.amount_value
        if self.per == "serving" and self.times_per_day:
            return self.amount_value * self.times_per_day
        return None


@dataclass
class Reminder:
    id: int
    item: str
    due_date: date
    note: str | None
    status: str
    created_by_name: str
    notify_count: int
    last_notified_at: datetime | None


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    for day in (d.day, 30, 29, 28):
        try:
            return date(year, month, day)
        except ValueError:
            continue
    raise ValueError(d)


def reminder_due(r: "ReminderDraft", default_base: date) -> date | None:
    """Дата напоминания: явная дата или база + дни/месяцы (считает код, не модель)."""
    if r.due_local:
        try:
            return date.fromisoformat(r.due_local.strip()[:10])
        except ValueError:
            return None
    base = default_base
    if r.base_local:
        try:
            base = date.fromisoformat(r.base_local.strip()[:10])
        except ValueError:
            pass
    if r.in_months and r.in_months > 0:
        base = add_months(base, r.in_months)
    elif not (r.in_days and r.in_days > 0):
        return None
    if r.in_days and r.in_days > 0:
        base = base + timedelta(days=r.in_days)
    return base


@dataclass
class PlanVersion:
    id: int
    valid_from: datetime
    general_notes: str | None
    created_by_name: str
    items: list[PlanItem] = field(default_factory=list)


@dataclass
class NormalizedEvent:
    """Проверенное кодом событие, готовое к записи."""

    category: str
    occurred_at: datetime
    time_approximate: bool
    present: bool
    item: str | None
    plan_item_id: int | None
    amount_value: float | None
    amount_unit: str | None
    amount_text: str | None
    eaten_fraction: float | None
    stool_consistency: str | None
    appetite_level: str | None
    details: str | None
    source_quote: str | None


# ---------- Нормализация того, что вернула модель ----------

_UNIT_ALIASES = {
    "g": ("g", 1), "г": ("g", 1), "гр": ("g", 1), "грамм": ("g", 1), "грамма": ("g", 1), "граммов": ("g", 1),
    "kg": ("g", 1000), "кг": ("g", 1000),
    "ml": ("ml", 1), "мл": ("ml", 1),
    "l": ("ml", 1000), "л": ("ml", 1000),
    "mg": ("mg", 1), "мг": ("mg", 1),
    "pcs": ("pcs", 1), "шт": ("pcs", 1), "штук": ("pcs", 1), "штуки": ("pcs", 1), "штука": ("pcs", 1),
}


def normalize_amount(value: float | None, unit: str | None) -> tuple[float | None, str | None]:
    if value is None or value < 0:
        return None, None
    if unit is None:
        return value, None
    key = re.sub(r"[.\s]+$", "", unit.strip().lower())
    if key in _UNIT_ALIASES:
        canon, mult = _UNIT_ALIASES[key]
        return value * mult, canon
    return value, unit.strip()


def _clean(s: str | None) -> str | None:
    if s is None:
        return None
    s = s.strip()
    return s or None


class EventRejected(ValueError):
    pass


def normalize_event(
    draft: EventDraft,
    *,
    message_time: datetime,
    now: datetime,
    tz: ZoneInfo,
    allowed_plan_item_ids: set[int],
) -> NormalizedEvent:
    if draft.occurred_at_local:
        try:
            occurred_at, date_only = parse_local(draft.occurred_at_local, tz)
        except ValueError as exc:
            raise EventRejected(f"не удалось разобрать время «{draft.occurred_at_local}»") from exc
        approximate = draft.time_approximate or date_only
    else:
        occurred_at, approximate = message_time, draft.time_approximate
    if occurred_at > now + timedelta(minutes=10):
        raise EventRejected("время события в будущем — запланированное не записывается как факт")
    if occurred_at < now - timedelta(days=366):
        raise EventRejected("событие старше года")

    fraction = draft.eaten_fraction
    if fraction is not None and not (0 <= fraction <= 1):
        fraction = None
    if draft.category not in EDIBLE:
        fraction = None
    amount_value, amount_unit = normalize_amount(draft.amount_value, _clean(draft.amount_unit))
    plan_item_id = draft.plan_item_id if draft.plan_item_id in allowed_plan_item_ids else None

    return NormalizedEvent(
        category=draft.category,
        occurred_at=occurred_at,
        time_approximate=approximate,
        present=draft.present,
        item=_clean(draft.item),
        plan_item_id=plan_item_id,
        amount_value=amount_value,
        amount_unit=amount_unit,
        amount_text=_clean(draft.amount_text),
        eaten_fraction=fraction,
        stool_consistency=draft.stool_consistency if draft.category == "stool" else None,
        appetite_level=draft.appetite_level if draft.category == "appetite" else None,
        details=_clean(draft.details),
        source_quote=_clean(draft.source_quote),
    )
