from datetime import datetime

import pytest

from darwin_diary.models import EventRejected, ParseResult, PlanDraft, normalize_event, strict_json_schema
from darwin_diary.timeutil import PeriodError, parse_period

from .conftest import TZ, ev

NOW = datetime(2026, 12, 10, 18, 0, tzinfo=TZ)


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


@pytest.mark.parametrize("model", [ParseResult, PlanDraft])
def test_strict_schema_requires_all_fields(model):
    schema = strict_json_schema(model)
    objects = [n for n in _walk(schema) if n.get("type") == "object" and "properties" in n]
    assert objects
    for obj in objects:
        assert obj["additionalProperties"] is False
        assert set(obj["required"]) == set(obj["properties"])
    assert not any("default" in n for n in _walk(schema))


def norm(draft, plan_ids=frozenset()):
    return normalize_event(draft, message_time=NOW, now=NOW, tz=TZ, allowed_plan_item_ids=set(plan_ids))


def test_units_are_normalized_and_unknown_amount_stays_unknown():
    assert (norm(ev("feeding", amount_value=0.2, amount_unit="кг")).amount_value,
            norm(ev("feeding", amount_value=0.2, amount_unit="кг")).amount_unit) == (200, "g")
    unknown = norm(ev("feeding", amount_text="полмиски"))
    assert unknown.amount_value is None and unknown.amount_unit is None and unknown.amount_text == "полмиски"
    assert norm(ev("feeding", amount_value=-5, amount_unit="g")).amount_value is None


def test_fraction_and_category_specific_fields():
    assert norm(ev("feeding", eaten_fraction=1.5)).eaten_fraction is None
    assert norm(ev("stool", eaten_fraction=1, appetite_level="normal")).eaten_fraction is None
    assert norm(ev("stool", appetite_level="normal")).appetite_level is None


def test_time_rules():
    assert norm(ev("vomit")).occurred_at == NOW
    e = norm(ev("vomit", occurred_at_local="2026-12-09"))
    assert e.time_approximate and e.occurred_at == datetime(2026, 12, 9, 12, 0, tzinfo=TZ)
    assert norm(ev("vomit", occurred_at_local="2026-12-09T08:15")).occurred_at.hour == 8
    with pytest.raises(EventRejected):
        norm(ev("feeding", occurred_at_local="2026-12-10 21:00"))  # будущее
    with pytest.raises(EventRejected):
        norm(ev("feeding", occurred_at_local="вчера"))


def test_plan_item_id_must_belong_to_current_plan():
    assert norm(ev("feeding", plan_item_id=7), {7}).plan_item_id == 7
    assert norm(ev("feeding", plan_item_id=8), {7}).plan_item_id is None


def test_parse_period():
    from datetime import date

    today = date(2026, 12, 10)
    assert parse_period("", today) == (today, today)
    assert parse_period("вчера", today) == (date(2026, 12, 9),) * 2
    assert parse_period("неделя", today) == (date(2026, 12, 4), today)
    assert parse_period("month", today) == (date(2026, 11, 11), today)
    assert parse_period("2026-12-05 2026-12-01", today) == (date(2026, 12, 1), date(2026, 12, 5))
    with pytest.raises(PeriodError):
        parse_period("когда-нибудь", today)
