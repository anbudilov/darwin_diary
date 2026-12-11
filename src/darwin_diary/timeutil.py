from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

LOCAL_FMT = "%Y-%m-%d %H:%M"


def fmt_local(dt: datetime, tz: ZoneInfo, fmt: str = LOCAL_FMT) -> str:
    return dt.astimezone(tz).strftime(fmt)


def parse_local(value: str, tz: ZoneInfo) -> tuple[datetime, bool]:
    """Разбирает локальное время из ответа модели.

    Возвращает (момент в tz, только_дата). Только дата превращается в полдень
    этого дня и должна помечаться как приблизительное время.
    """
    value = value.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=tz), False
        except ValueError:
            pass
    d = date.fromisoformat(value)
    return datetime.combine(d, time(12, 0), tzinfo=tz), True


def day_start(d: date, tz: ZoneInfo) -> datetime:
    return datetime.combine(d, time.min, tzinfo=tz)


def period_bounds(start: date, end: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """Полуоткрытый интервал [начало start; начало дня после end)."""
    return day_start(start, tz), day_start(end + timedelta(days=1), tz)


def days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


class PeriodError(ValueError):
    pass


def parse_period(arg: str, today: date) -> tuple[date, date]:
    """Период отчёта по аргументу команды /report."""
    arg = (arg or "").strip().lower()
    if arg in ("", "day", "today", "день", "сегодня"):
        return today, today
    if arg in ("yesterday", "вчера"):
        y = today - timedelta(days=1)
        return y, y
    if arg in ("week", "неделя", "7"):
        return today - timedelta(days=6), today
    if arg in ("month", "месяц", "30"):
        return today - timedelta(days=29), today
    parts = arg.replace("—", " ").replace("..", " ").split()
    try:
        if len(parts) == 1:
            d = date.fromisoformat(parts[0])
            return d, d
        if len(parts) == 2:
            a, b = date.fromisoformat(parts[0]), date.fromisoformat(parts[1])
            if a > b:
                a, b = b, a
            return a, b
    except ValueError as exc:
        raise PeriodError(str(exc)) from exc
    raise PeriodError(arg)
