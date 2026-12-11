from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime
from typing import Any

import asyncpg

from .models import Event, NormalizedEvent, PlanItem, PlanItemDraft, PlanVersion, Reminder

_EVENT_COLS = (
    "category, occurred_at, time_approximate, present, item, plan_item_id, amount_value, amount_unit, "
    "amount_text, eaten_fraction, stool_consistency, appetite_level, details, source_quote"
)


def _f(v: Any) -> float | None:
    return None if v is None else float(v)


def _event(r: asyncpg.Record) -> Event:
    return Event(
        id=r["id"],
        source_message_id=r["source_message_id"],
        author_id=r["author_id"],
        author_name=r["author_name"],
        category=r["category"],
        occurred_at=r["occurred_at"],
        time_approximate=r["time_approximate"],
        present=r["present"],
        item=r["item"],
        plan_item_id=r["plan_item_id"],
        amount_value=_f(r["amount_value"]),
        amount_unit=r["amount_unit"],
        amount_text=r["amount_text"],
        eaten_fraction=_f(r["eaten_fraction"]),
        stool_consistency=r["stool_consistency"],
        appetite_level=r["appetite_level"],
        details=r["details"],
        source_quote=r["source_quote"],
        edited=r["updated_at"] is not None,
    )


def _plan_item(r: asyncpg.Record) -> PlanItem:
    return PlanItem(
        id=r["id"],
        kind=r["kind"],
        name=r["name"],
        amount_value=_f(r["amount_value"]),
        amount_unit=r["amount_unit"],
        per=r["per"],
        times_per_day=r["times_per_day"],
        schedule=r["schedule"],
        notes=r["notes"],
        course_end=r["course_end"],
    )


def _reminder(r: asyncpg.Record) -> Reminder:
    return Reminder(id=r["id"], item=r["item"], due_date=r["due_date"], note=r["note"], status=r["status"],
                    created_by_name=r["created_by_name"], notify_count=r["notify_count"],
                    last_notified_at=r["last_notified_at"])


def _event_values(ev: NormalizedEvent) -> tuple:
    return (
        ev.category, ev.occurred_at, ev.time_approximate, ev.present, ev.item, ev.plan_item_id,
        ev.amount_value, ev.amount_unit, ev.amount_text, ev.eaten_fraction, ev.stool_consistency,
        ev.appetite_level, ev.details, ev.source_quote,
    )


def _snapshot(e: Event) -> dict[str, Any]:
    d = asdict(e)
    d["occurred_at"] = e.occurred_at.isoformat()
    d.pop("edited", None)
    return d


class Repo:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    # ---------- исходные сообщения ----------

    async def upsert_source(
        self, *, chat_id: int, tg_message_id: int, author_id: int, author_name: str, kind: str, sent_at: datetime
    ) -> tuple[int, bool]:
        """Возвращает (id, уже_обработано). Повторная доставка того же апдейта не дублирует записи."""
        row = await self.pool.fetchrow(
            """
            INSERT INTO source_messages (chat_id, tg_message_id, author_id, author_name, kind, sent_at)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (chat_id, tg_message_id) DO UPDATE SET chat_id = EXCLUDED.chat_id
            RETURNING id, processed_at
            """,
            chat_id, tg_message_id, author_id, author_name, kind, sent_at,
        )
        return row["id"], row["processed_at"] is not None

    async def set_source_text(self, source_id: int, text: str | None, edited_at: datetime | None = None) -> None:
        await self.pool.execute(
            "UPDATE source_messages SET text = $2, edited_at = COALESCE($3, edited_at) WHERE id = $1",
            source_id, text, edited_at,
        )

    async def mark_processed(self, source_id: int, clarification: str | None) -> None:
        await self.pool.execute(
            "UPDATE source_messages SET processed_at = now(), clarification = $2 WHERE id = $1",
            source_id, clarification,
        )

    async def mark_imported(self, source_id: int) -> None:
        await self.pool.execute("UPDATE source_messages SET imported_at = now() WHERE id = $1", source_id)

    async def undo_import(self) -> tuple[int, int]:
        """Полностью удаляет импортированные сообщения и всё, что из них записано. Возвращает (сообщений, событий)."""
        async with self.pool.acquire() as conn, conn.transaction():
            src = [r["id"] for r in await conn.fetch("SELECT id FROM source_messages WHERE imported_at IS NOT NULL")]
            ev = [r["id"] for r in await conn.fetch(
                "SELECT id FROM events WHERE source_message_id = ANY($1::bigint[])", src)]
            await conn.execute(
                "DELETE FROM event_revisions WHERE event_id = ANY($1::bigint[]) OR via_message_id = ANY($2::bigint[])",
                ev, src)
            await conn.execute("DELETE FROM events WHERE id = ANY($1::bigint[])", ev)
            await conn.execute("DELETE FROM bot_replies WHERE source_message_id = ANY($1::bigint[])", src)
            await conn.execute("DELETE FROM source_messages WHERE id = ANY($1::bigint[])", src)
        return len(src), len(ev)

    async def get_source(self, source_id: int) -> asyncpg.Record | None:
        return await self.pool.fetchrow("SELECT * FROM source_messages WHERE id = $1", source_id)

    async def get_source_by_tg(self, chat_id: int, tg_message_id: int) -> asyncpg.Record | None:
        return await self.pool.fetchrow(
            "SELECT * FROM source_messages WHERE chat_id = $1 AND tg_message_id = $2", chat_id, tg_message_id
        )

    async def add_bot_reply(self, chat_id: int, bot_message_id: int, source_id: int) -> None:
        await self.pool.execute(
            "INSERT INTO bot_replies (chat_id, bot_message_id, source_message_id) VALUES ($1, $2, $3) "
            "ON CONFLICT DO NOTHING",
            chat_id, bot_message_id, source_id,
        )

    async def source_by_bot_reply(self, chat_id: int, bot_message_id: int) -> asyncpg.Record | None:
        return await self.pool.fetchrow(
            """
            SELECT s.* FROM bot_replies b JOIN source_messages s ON s.id = b.source_message_id
            WHERE b.chat_id = $1 AND b.bot_message_id = $2
            """,
            chat_id, bot_message_id,
        )

    async def open_clarifications(self, since: datetime) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT * FROM source_messages WHERE clarification IS NOT NULL AND sent_at >= $1 ORDER BY sent_at",
            since,
        )

    # ---------- события ----------

    async def insert_event(
        self, conn: asyncpg.Connection, source_id: int, author_id: int, author_name: str, ev: NormalizedEvent
    ) -> Event:
        row = await conn.fetchrow(
            f"""
            INSERT INTO events (source_message_id, author_id, author_name, {_EVENT_COLS})
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17)
            RETURNING *
            """,
            source_id, author_id, author_name, *_event_values(ev),
        )
        return _event(row)

    async def update_event(
        self, conn: asyncpg.Connection, event_id: int, ev: NormalizedEvent,
        *, actor_id: int, actor_name: str, via_source_id: int | None,
    ) -> Event | None:
        before = await conn.fetchrow("SELECT * FROM events WHERE id = $1 AND deleted_at IS NULL FOR UPDATE", event_id)
        if before is None:
            return None
        row = await conn.fetchrow(
            """
            UPDATE events SET category = $2, occurred_at = $3, time_approximate = $4, present = $5, item = $6,
                plan_item_id = $7, amount_value = $8, amount_unit = $9, amount_text = $10, eaten_fraction = $11,
                stool_consistency = $12, appetite_level = $13, details = $14, source_quote = $15, updated_at = now()
            WHERE id = $1 RETURNING *
            """,
            event_id, *_event_values(ev),
        )
        after = _event(row)
        await conn.execute(
            """
            INSERT INTO event_revisions (event_id, change_kind, changed_by_id, changed_by_name, via_message_id, before, after)
            VALUES ($1, 'update', $2, $3, $4, $5, $6)
            """,
            event_id, actor_id, actor_name, via_source_id, _snapshot(_event(before)), _snapshot(after),
        )
        return after

    async def delete_event(
        self, conn: asyncpg.Connection, event_id: int, *, actor_id: int, actor_name: str, via_source_id: int | None
    ) -> Event | None:
        before = await conn.fetchrow("SELECT * FROM events WHERE id = $1 AND deleted_at IS NULL FOR UPDATE", event_id)
        if before is None:
            return None
        await conn.execute("UPDATE events SET deleted_at = now() WHERE id = $1", event_id)
        await conn.execute(
            """
            INSERT INTO event_revisions (event_id, change_kind, changed_by_id, changed_by_name, via_message_id, before)
            VALUES ($1, 'delete', $2, $3, $4, $5)
            """,
            event_id, actor_id, actor_name, via_source_id, _snapshot(_event(before)),
        )
        return _event(before)

    async def events_by_source(self, source_id: int) -> list[Event]:
        rows = await self.pool.fetch(
            "SELECT * FROM events WHERE source_message_id = $1 AND deleted_at IS NULL ORDER BY occurred_at, id",
            source_id,
        )
        return [_event(r) for r in rows]

    async def events_between(self, start: datetime, end: datetime) -> list[Event]:
        rows = await self.pool.fetch(
            "SELECT * FROM events WHERE deleted_at IS NULL AND occurred_at >= $1 AND occurred_at < $2 "
            "ORDER BY occurred_at, id",
            start, end,
        )
        return [_event(r) for r in rows]

    async def recent_events(self, limit: int, before: datetime | None = None) -> list[Event]:
        """Последние события (по времени события), не позже before."""
        rows = await self.pool.fetch(
            "SELECT * FROM events WHERE deleted_at IS NULL AND ($2::timestamptz IS NULL OR occurred_at <= $2) "
            "ORDER BY occurred_at DESC, id DESC LIMIT $1",
            limit, before,
        )
        return [_event(r) for r in reversed(rows)]

    # ---------- план ----------

    async def create_plan_draft(
        self, *, valid_from: datetime, general_notes: str | None, source_text: str,
        author_id: int, author_name: str, items: list[tuple[PlanItemDraft, date | None]],
    ) -> int:
        async with self.pool.acquire() as conn, conn.transaction():
            plan_id = await conn.fetchval(
                """
                INSERT INTO plan_versions (status, valid_from, general_notes, source_text, created_by_id, created_by_name)
                VALUES ('draft', $1, $2, $3, $4, $5) RETURNING id
                """,
                valid_from, general_notes, source_text, author_id, author_name,
            )
            for it, course_end in items:
                await conn.execute(
                    """
                    INSERT INTO plan_items (plan_version_id, kind, name, amount_value, amount_unit, per,
                                            times_per_day, schedule, notes, course_end)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                    """,
                    plan_id, it.kind, it.name, it.amount_value, it.amount_unit, it.per,
                    it.times_per_day, it.schedule, it.notes, course_end,
                )
        return plan_id

    async def set_plan_status(self, plan_id: int, status: str) -> bool:
        """Меняет статус только у черновика; возвращает False, если черновик уже обработан."""
        res = await self.pool.execute(
            "UPDATE plan_versions SET status = $2, activated_at = CASE WHEN $2 = 'active' THEN now() END "
            "WHERE id = $1 AND status = 'draft'",
            plan_id, status,
        )
        return res.endswith(" 1")

    async def _load_plans(self, rows: list[asyncpg.Record]) -> list[PlanVersion]:
        plans = [
            PlanVersion(id=r["id"], valid_from=r["valid_from"], general_notes=r["general_notes"],
                        created_by_name=r["created_by_name"])
            for r in rows
        ]
        if plans:
            items = await self.pool.fetch(
                "SELECT * FROM plan_items WHERE plan_version_id = ANY($1::bigint[]) ORDER BY id",
                [p.id for p in plans],
            )
            by_plan = {p.id: p for p in plans}
            for r in items:
                by_plan[r["plan_version_id"]].items.append(_plan_item(r))
        return plans

    async def get_plan(self, plan_id: int) -> PlanVersion | None:
        rows = await self.pool.fetch("SELECT * FROM plan_versions WHERE id = $1", plan_id)
        plans = await self._load_plans(rows)
        return plans[0] if plans else None

    async def plan_at(self, moment: datetime) -> PlanVersion | None:
        rows = await self.pool.fetch(
            "SELECT * FROM plan_versions WHERE status = 'active' AND valid_from <= $1 "
            "ORDER BY valid_from DESC, id DESC LIMIT 1",
            moment,
        )
        plans = await self._load_plans(rows)
        return plans[0] if plans else None

    async def plans_for_period(self, start: datetime, end: datetime) -> list[PlanVersion]:
        """Версия, действовавшая на начало периода, и все версии, вступившие в силу внутри него."""
        rows = await self.pool.fetch(
            """
            (SELECT * FROM plan_versions WHERE status = 'active' AND valid_from <= $1
             ORDER BY valid_from DESC, id DESC LIMIT 1)
            UNION
            (SELECT * FROM plan_versions WHERE status = 'active' AND valid_from > $1 AND valid_from < $2)
            ORDER BY valid_from, id
            """,
            start, end,
        )
        return await self._load_plans(rows)

    async def plan_items_by_ids(self, ids: list[int]) -> dict[int, PlanItem]:
        if not ids:
            return {}
        rows = await self.pool.fetch("SELECT * FROM plan_items WHERE id = ANY($1::bigint[])", ids)
        return {r["id"]: _plan_item(r) for r in rows}

    # ---------- напоминания ----------

    async def create_reminder(
        self, conn: asyncpg.Connection, *, item: str, due_date: date, note: str | None,
        author_id: int, author_name: str, source_id: int | None,
    ) -> Reminder:
        row = await conn.fetchrow(
            """
            INSERT INTO reminders (item, due_date, note, created_by_id, created_by_name, source_message_id)
            VALUES ($1, $2, $3, $4, $5, $6) RETURNING *
            """,
            item, due_date, note, author_id, author_name, source_id,
        )
        return _reminder(row)

    async def close_reminder(
        self, conn: asyncpg.Connection | asyncpg.Pool, reminder_id: int, status: str, *,
        by_name: str, event_id: int | None = None,
    ) -> Reminder | None:
        row = await conn.fetchrow(
            """
            UPDATE reminders SET status = $2, closed_at = now(), closed_by_name = $3, closed_event_id = $4
            WHERE id = $1 AND status = 'pending' RETURNING *
            """,
            reminder_id, status, by_name, event_id,
        )
        return _reminder(row) if row else None

    async def get_reminder(self, reminder_id: int) -> Reminder | None:
        row = await self.pool.fetchrow("SELECT * FROM reminders WHERE id = $1", reminder_id)
        return _reminder(row) if row else None

    async def pending_reminders(self) -> list[Reminder]:
        rows = await self.pool.fetch("SELECT * FROM reminders WHERE status = 'pending' ORDER BY due_date, id")
        return [_reminder(r) for r in rows]

    async def mark_reminder_notified(self, reminder_id: int, at: datetime) -> None:
        await self.pool.execute(
            "UPDATE reminders SET last_notified_at = $2, notify_count = notify_count + 1 WHERE id = $1",
            reminder_id, at,
        )
