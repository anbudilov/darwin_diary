from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from html import escape
from typing import Any
from zoneinfo import ZoneInfo

from . import fmt, report
from .llm import DiaryLLM, llm_error_text, log_llm_error
from .models import (
    Event, EventRejected, NormalizedEvent, PlanItemDraft, ParseResult, Reminder, normalize_amount, normalize_event,
    reminder_due,
)
from .repo import Repo
from .timeutil import PeriodError, fmt_local, parse_local, parse_period, period_bounds

log = logging.getLogger(__name__)

MAX_REPORT_DAYS = 366
RECENT_CONTEXT_EVENTS = 40
OPEN_QUESTION_WINDOW = timedelta(hours=3)


@dataclass
class Incoming:
    chat_id: int
    tg_message_id: int
    author_id: int
    author_name: str
    kind: str  # text | voice
    sent_at: datetime
    is_private: bool = False
    reply_to_bot_message_id: int | None = None
    text: str | None = None
    voice: bytes | None = None
    historical: bool = False  # загружено из экспорта истории, а не пришло сейчас


@dataclass
class Document:
    filename: str
    data: bytes
    caption: str


@dataclass
class Reply:
    text: str
    document: Document | None = None
    buttons: list[tuple[str, str]] = field(default_factory=list)  # (подпись, callback_data)
    source_id: int | None = None  # к какому исходному сообщению привязать ответ бота
    skipped_intent: str | None = None  # для импорта истории: отчёт/план не выполнялись
    question: str | None = None
    failed: bool = False  # сообщение не разобрано из-за ошибки и останется необработанным
    error_kind: str | None = None  # quota | auth | rate — известная причина отказа OpenAI


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Diary:
    def __init__(
        self, repo: Repo, llm: DiaryLLM, *, tz: ZoneInfo, dog_name: str, report_llm_summary: bool = True,
        clock: Callable[[], datetime] = _utcnow, remind_at: time = time(10, 0),
    ):
        self.repo = repo
        self.llm = llm
        self.tz = tz
        self.dog = dog_name
        self.report_llm_summary = report_llm_summary
        self.clock = clock
        self.remind_at = remind_at

    # ---------- вспомогательное ----------

    def _local(self, dt: datetime) -> str:
        return fmt_local(dt, self.tz)

    def _when(self, dt: datetime, approximate: bool = False) -> str:
        local = dt.astimezone(self.tz)
        today = self.clock().astimezone(self.tz).date()
        s = local.strftime("%H:%M") if local.date() == today else local.strftime("%d.%m %H:%M")
        return ("~" if approximate else "") + s

    def _event_line(self, e: Event, with_author: bool = False) -> str:
        who = f" — {escape(e.author_name)}" if with_author else ""
        return f"• {self._when(e.occurred_at, e.time_approximate)} {escape(fmt.describe(e))}{who} <code>#{e.id}</code>"

    def _event_ctx(self, e: Event) -> dict[str, Any]:
        return {
            "id": e.id, "time_local": self._local(e.occurred_at), "time_approximate": e.time_approximate,
            "category": e.category, "present": e.present, "item": e.item, "plan_item_id": e.plan_item_id,
            "amount_value": e.amount_value, "amount_unit": e.amount_unit, "amount_text": e.amount_text,
            "eaten_fraction": e.eaten_fraction, "stool_consistency": e.stool_consistency,
            "appetite_level": e.appetite_level, "details": e.details, "author": e.author_name,
        }

    # ---------- входящие сообщения ----------

    async def handle_message(self, inc: Incoming) -> Reply | None:
        source_id, processed = await self.repo.upsert_source(
            chat_id=inc.chat_id, tg_message_id=inc.tg_message_id, author_id=inc.author_id,
            author_name=inc.author_name, kind=inc.kind, sent_at=inc.sent_at,
        )
        if processed:
            log.info("Сообщение %s уже обработано, пропускаю", source_id)
            return None

        text, prefix = inc.text, ""
        if inc.kind == "voice":
            try:
                text = await self.llm.transcribe(inc.voice or b"", "voice.ogg")
            except Exception as exc:
                kind = log_llm_error(log, exc, f"Ошибка распознавания голосового {source_id}")
                return Reply(llm_error_text(kind, "распознать голосовое",
                                            "⚠️ Не удалось распознать голосовое. Попробуйте ещё раз или напишите текстом."),
                             source_id=source_id, failed=True, error_kind=kind)
            prefix = f"🎙 <i>{escape(text)}</i>\n" if text else ""
        text = (text or "").strip()
        await self.repo.set_source_text(source_id, text or None)
        if not text:
            await self.repo.mark_processed(source_id, None)
            return Reply("⚠️ В сообщении не удалось разобрать текст.", source_id=source_id)

        reply_src = None
        if inc.reply_to_bot_message_id is not None:
            reply_src = await self.repo.source_by_bot_reply(inc.chat_id, inc.reply_to_bot_message_id)
        return await self._process(source_id, inc, text, reply_src=reply_src, edited=False, prefix=prefix)

    async def handle_edit(self, inc: Incoming) -> Reply | None:
        src = await self.repo.get_source_by_tg(inc.chat_id, inc.tg_message_id)
        if src is None or src["processed_at"] is None:
            return await self.handle_message(inc)
        text = (inc.text or "").strip()
        await self.repo.set_source_text(src["id"], text or None, edited_at=self.clock())
        if not text:
            return None
        return await self._process(src["id"], inc, text, reply_src=None, edited=True, prefix="")

    async def _process(
        self, source_id: int, inc: Incoming, text: str, *, reply_src: Any, edited: bool, prefix: str
    ) -> Reply | None:
        now = self.clock()
        plan = await self.repo.plan_at(inc.sent_at)
        plan_ids = {it.id for it in plan.items} if plan else set()

        # для старых сообщений из истории контекст — события вокруг момента сообщения, а не самые свежие
        before = inc.sent_at + timedelta(hours=12) if inc.historical else None
        context_events: dict[int, Event] = {
            e.id: e for e in await self.repo.recent_events(RECENT_CONTEXT_EVENTS, before=before)
        }
        reply_ctx = None
        if reply_src is not None:
            evs = await self.repo.events_by_source(reply_src["id"])
            context_events.update({e.id: e for e in evs})
            reply_ctx = {
                "original_text": reply_src["text"], "original_author": reply_src["author_name"],
                "original_sent_at_local": self._local(reply_src["sent_at"]),
                "bot_question": reply_src["clarification"], "events": [self._event_ctx(e) for e in evs],
            }
        edited_ctx = None
        if edited:
            evs = await self.repo.events_by_source(source_id)
            context_events.update({e.id: e for e in evs})
            edited_ctx = {"events": [self._event_ctx(e) for e in evs]}
        open_questions = []
        for r in await self.repo.open_clarifications(now - OPEN_QUESTION_WINDOW):
            if r["id"] == source_id:
                continue
            evs = await self.repo.events_by_source(r["id"])
            context_events.update({e.id: e for e in evs})
            open_questions.append({
                "author": r["author_name"], "asked_at_local": self._local(r["sent_at"]),
                "original_text": r["text"], "question": r["clarification"],
                "events": [self._event_ctx(e) for e in evs],
            })

        pending_reminders = await self.repo.pending_reminders()
        ctx = {
            "dog": self.dog, "timezone": str(self.tz), "now_local": self._local(now),
            "message": {"author": inc.author_name, "sent_at_local": self._local(inc.sent_at),
                        "kind": inc.kind, "text": text},
            "plan_items": [
                {"id": it.id, "kind": it.kind, "name": it.name, "amount": fmt.amount(it.amount_value, it.amount_unit),
                 "per": it.per, "times_per_day": it.times_per_day, "schedule": it.schedule,
                 "course_end": it.course_end.isoformat() if it.course_end else None}
                for it in (plan.items if plan else [])
            ],
            "recent_events": [self._event_ctx(e) for e in context_events.values()],
            "pending_reminders": [
                {"id": r.id, "item": r.item, "due_date": r.due_date.isoformat(), "note": r.note}
                for r in pending_reminders
            ],
            "reply_to": reply_ctx,
            "edited_message": edited_ctx,
            "open_questions": open_questions,
        }
        try:
            result = await self.llm.parse_message(ctx)
        except Exception as exc:
            kind = log_llm_error(log, exc, f"Ошибка разбора сообщения {source_id}")
            return Reply(prefix + llm_error_text(
                kind, "записать сообщение",
                "⚠️ Не получилось разобрать сообщение: сервис разбора недоступен. "
                "Текст сохранён, но в дневник не попал — отправьте его ещё раз чуть позже."),
                source_id=source_id, failed=True, error_kind=kind)

        if inc.historical and result.intent in ("report", "plan"):
            await self.repo.mark_processed(source_id, None)
            return Reply("", source_id=source_id, skipped_intent=result.intent)
        if not edited and result.intent == "report":
            await self.repo.mark_processed(source_id, None)
            r = await self._report_from_result(result)
            r.text = prefix + r.text
            return r
        if not edited and result.intent == "plan":
            await self.repo.mark_processed(source_id, None)
            r = await self.plan_from_text(text, inc.author_id, inc.author_name)
            r.text = prefix + r.text
            return r

        return await self._apply(source_id, inc, result, context_events, plan_ids, reply_src, edited, prefix,
                                 {r.id for r in pending_reminders})

    async def _apply(
        self, source_id: int, inc: Incoming, result: ParseResult, context_events: dict[int, Event],
        plan_ids: set[int], reply_src: Any, edited: bool, prefix: str, pending_ids: set[int],
    ) -> Reply | None:
        now = self.clock()
        today = now.astimezone(self.tz).date()
        reminders_new: list[Reminder] = []
        reminders_closed: list[Reminder] = []
        saved: list[Event] = []
        updated: list[Event] = []
        deleted: list[Event] = []
        problems: list[str] = []
        async with self.repo.pool.acquire() as conn, conn.transaction():
            for ch in result.changes:
                existing = context_events.get(ch.event_id)
                if existing is None:
                    problems.append(f"#{ch.event_id}: запись не найдена среди недавних, исправьте через /del")
                    continue
                if ch.action == "delete":
                    ev = await self.repo.delete_event(conn, ch.event_id, actor_id=inc.author_id,
                                                      actor_name=inc.author_name, via_source_id=source_id)
                    if ev:
                        deleted.append(ev)
                    continue
                if ch.event is None:
                    continue
                allowed = plan_ids | ({existing.plan_item_id} if existing.plan_item_id else set())
                try:
                    norm = normalize_event(ch.event, message_time=existing.occurred_at, now=now, tz=self.tz,
                                           allowed_plan_item_ids=allowed)
                except EventRejected as exc:
                    problems.append(f"#{ch.event_id}: {exc}")
                    continue
                ev = await self.repo.update_event(conn, ch.event_id, norm, actor_id=inc.author_id,
                                                  actor_name=inc.author_name, via_source_id=source_id)
                if ev:
                    updated.append(ev)
            for draft in result.new_events:
                try:
                    norm: NormalizedEvent = normalize_event(
                        draft, message_time=inc.sent_at, now=now, tz=self.tz, allowed_plan_item_ids=plan_ids)
                except EventRejected as exc:
                    problems.append(f"«{draft.source_quote}»: {exc}")
                    continue
                saved.append(await self.repo.insert_event(conn, source_id, inc.author_id, inc.author_name, norm))

            given = next((e.id for e in saved if e.category == "medication" and e.present), None)
            for rid in dict.fromkeys(result.fulfilled_reminder_ids):
                if rid in pending_ids:
                    closed = await self.repo.close_reminder(conn, rid, "done", by_name=inc.author_name, event_id=given)
                    if closed:
                        reminders_closed.append(closed)
            for rd in result.reminders:
                due = reminder_due(rd, inc.sent_at.astimezone(self.tz).date())
                if due is None or not rd.item.strip():
                    problems.append(f"напоминание «{rd.item}»: не понял дату")
                    continue
                if due < today and inc.historical:
                    continue  # из старой истории ставим только будущие напоминания
                reminders_new.append(await self.repo.create_reminder(
                    conn, item=rd.item.strip(), due_date=due, note=(rd.note or "").strip() or None,
                    author_id=inc.author_id, author_name=inc.author_name, source_id=source_id))

        question = (result.clarification_question or "").strip() or None
        await self.repo.mark_processed(source_id, question)
        if reply_src is not None and reply_src["clarification"] and (saved or updated or deleted):
            await self.repo.mark_processed(reply_src["id"], None)

        if not (saved or updated or deleted or problems or question or reminders_new or reminders_closed):
            if inc.is_private or reply_src is not None or edited:
                return Reply(prefix + "В сообщении нет записей для дневника.", source_id=source_id)
            return None  # обычный разговор в общем чате — молчим

        lines = [prefix.rstrip("\n")] if prefix else []
        if saved:
            lines.append(f"✅ Записано ({escape(inc.author_name)}):")
            lines += [self._event_line(e) for e in saved]
        if updated:
            lines.append("✏️ Исправлено:" if not edited else "✏️ Обновлено по отредактированному сообщению:")
            lines += [self._event_line(e) for e in updated]
        if deleted:
            lines.append("🗑 Удалено:")
            lines += [self._event_line(e) for e in deleted]
        for r in reminders_new:
            past = " (дата уже прошла — напомню при ближайшей проверке)" if r.due_date < today else ""
            lines.append(f"⏰ Напомню {r.due_date:%d.%m.%Y} в {self.remind_at:%H:%M}: {escape(r.item)}{past} "
                         f"<code>R{r.id}</code>")
        for r in reminders_closed:
            lines.append(f"✅ Напоминание закрыто: {escape(r.item)} (было на {r.due_date:%d.%m})")
        if problems:
            lines.append("⚠️ Не записано: " + escape("; ".join(problems)))
        if question:
            lines.append(f"❓ {escape(question)}\n<i>Ответьте на это сообщение.</i>")
        return Reply("\n".join(lines), source_id=source_id, question=question)

    # ---------- отчёты ----------

    async def _report_from_result(self, result: ParseResult) -> Reply:
        today = self.clock().astimezone(self.tz).date()
        try:
            start = date.fromisoformat(result.report_from) if result.report_from else today
            end = date.fromisoformat(result.report_to) if result.report_to else today
        except ValueError:
            start = end = today
        return await self.report(min(start, end), max(start, end))

    async def report_command(self, arg: str) -> Reply:
        today = self.clock().astimezone(self.tz).date()
        try:
            start, end = parse_period(arg, today)
        except PeriodError:
            return Reply("Не понял период. Примеры: /report, /report вчера, /report неделя, /report месяц, "
                         "/report 2026-12-01 2026-12-10")
        return await self.report(start, end)

    async def report(self, start: date, end: date) -> Reply:
        if (end - start).days + 1 > MAX_REPORT_DAYS:
            return Reply(f"Период слишком длинный: максимум {MAX_REPORT_DAYS} дней.")
        s, e = period_bounds(start, end, self.tz)
        events = await self.repo.events_between(s, e)
        plans = await self.repo.plans_for_period(s, e)
        all_items = await self.repo.plan_items_by_ids(sorted({ev.plan_item_id for ev in events if ev.plan_item_id}))
        rep = report.compute(dog=self.dog, start=start, end=end, tz=self.tz, events=events, plans=plans,
                             all_plan_items=all_items, now=self.clock())
        summary = None
        if self.report_llm_summary and events:
            try:
                summary = await self.llm.summarize_report(report.facts(rep))
            except Exception:
                log.warning("LLM-резюме отчёта не получено", exc_info=True)
        html_doc = report.render_html(rep, summary)
        return Reply(
            report.chat_summary(rep),
            document=Document(
                filename=f"darwin_{start:%Y%m%d}-{end:%Y%m%d}.html",
                data=html_doc.encode("utf-8"),
                caption="Полный отчёт с хронологией: откройте в браузере, распечатайте или перешлите ветеринару.",
            ),
        )

    # ---------- просмотр и правки ----------

    async def today(self) -> Reply:
        now = self.clock()
        d = now.astimezone(self.tz).date()
        s, e = period_bounds(d, d, self.tz)
        events = await self.repo.events_between(s, e)
        lines = [f"<b>Сегодня, {d:%d.%m}</b>"]
        plan = await self.repo.plan_at(now)
        all_items = await self.repo.plan_items_by_ids(sorted({ev.plan_item_id for ev in events if ev.plan_item_id}))
        progress = report.plan_progress(plan, events, all_items, d, self.tz)
        if progress:
            lines.append("<b>По плану</b>")
            lines += [f"• {escape(p)}" for p in progress]
            lines.append("<b>Записи</b>")
        feedings = [ev for ev in events if ev.category == "feeding" and ev.present]
        if not feedings:
            last = [ev for ev in await self.repo.recent_events(50) if ev.category == "feeding" and ev.present]
            if last:
                lf = last[-1]
                lines.append(f"Сегодня кормлений не записано. Последнее: {self._when(lf.occurred_at)} "
                             f"({escape(lf.author_name)}).")
            else:
                lines.append("Кормлений ещё не записано.")
        if events:
            lines += [self._event_line(ev, with_author=True) for ev in events]
        else:
            lines.append("Записей за сегодня нет.")
        return Reply("\n".join(lines))

    async def history(self, n: int = 15) -> Reply:
        n = max(1, min(n, 50))
        events = await self.repo.recent_events(n)
        if not events:
            return Reply("Записей пока нет.")
        return Reply(f"<b>Последние записи ({len(events)})</b>\n"
                     + "\n".join(self._event_line(e, with_author=True) for e in events)
                     + "\n<i>Удалить: /del номер. Исправить: ответьте на подтверждение записи или напишите, "
                       "что поменять, указав #номер.</i>")

    async def delete(self, event_id: int, actor_id: int, actor_name: str) -> Reply:
        async with self.repo.pool.acquire() as conn, conn.transaction():
            ev = await self.repo.delete_event(conn, event_id, actor_id=actor_id, actor_name=actor_name,
                                              via_source_id=None)
        if ev is None:
            return Reply(f"Запись #{event_id} не найдена или уже удалена.")
        return Reply(f"🗑 Удалено:\n{self._event_line(ev, with_author=True)}")

    # ---------- план ----------

    async def show_plan(self) -> Reply:
        plan = await self.repo.plan_at(self.clock())
        if plan is None:
            return Reply("План питания не задан. Отправьте /plan и описание: корм, нормы, расписание, лакомства, "
                         "ограничения, назначения ветеринара.")
        return Reply(fmt.plan_html(plan, self.tz, "Текущий план питания"))

    async def plan_from_text(self, text: str, author_id: int, author_name: str) -> Reply:
        now = self.clock()
        current = await self.repo.plan_at(now)
        ctx = {
            "now_local": self._local(now),
            "current_plan": None if current is None else {
                "general_notes": current.general_notes,
                "items": [
                    {"kind": it.kind, "name": it.name, "amount_value": it.amount_value, "amount_unit": it.amount_unit,
                     "per": it.per, "times_per_day": it.times_per_day, "schedule": it.schedule, "notes": it.notes,
                     "course_end": it.course_end.isoformat() if it.course_end else None}
                    for it in current.items
                ],
            },
            "text": text,
        }
        try:
            draft = await self.llm.parse_plan(ctx)
        except Exception as exc:
            kind = log_llm_error(log, exc, "Ошибка разбора плана")
            return Reply(llm_error_text(kind, "разобрать план",
                                        "⚠️ Не получилось разобрать план: сервис разбора недоступен. Попробуйте позже."),
                         failed=True, error_kind=kind)
        if not draft.items:
            q = draft.clarification_question or "Не нашёл в тексте пунктов плана."
            return Reply(f"❓ {escape(q)}")

        valid_from = now
        if draft.valid_from_local:
            try:
                valid_from, _ = parse_local(draft.valid_from_local, self.tz)
                if len(draft.valid_from_local.strip()) == 10:  # только дата — с начала дня
                    valid_from = valid_from.replace(hour=0, minute=0)
            except ValueError:
                valid_from = now
        items: list[tuple[PlanItemDraft, date | None]] = []
        for it in draft.items:
            if not it.name.strip():
                continue
            value, unit = normalize_amount(it.amount_value, it.amount_unit)
            items.append((it.model_copy(update={
                "name": it.name.strip(), "amount_value": value, "amount_unit": unit,
                "times_per_day": it.times_per_day if it.times_per_day and it.times_per_day > 0 else None,
            }), self._course_end(it, valid_from)))
        plan_id = await self.repo.create_plan_draft(
            valid_from=valid_from, general_notes=draft.general_notes, source_text=text,
            author_id=author_id, author_name=author_name, items=items,
        )
        plan = await self.repo.get_plan(plan_id)
        assert plan is not None
        body = fmt.plan_html(plan, self.tz, "Черновик плана питания")
        if draft.clarification_question:
            body += f"\n❓ {escape(draft.clarification_question)}"
        body += "\nСохранить как действующий план? Если что-то не так — отмените и пришлите исправленный текст."
        return Reply(body, buttons=[("✅ Сохранить", f"plan:ok:{plan_id}"), ("❌ Отменить", f"plan:no:{plan_id}")])

    def _course_end(self, it: PlanItemDraft, valid_from: datetime) -> date | None:
        """Последний день курса: явная дата или начало плана + число дней (считает код, не модель)."""
        if it.course_end_local:
            try:
                return date.fromisoformat(it.course_end_local.strip()[:10])
            except ValueError:
                pass
        if it.course_days and it.course_days > 0:
            return valid_from.astimezone(self.tz).date() + timedelta(days=it.course_days - 1)
        return None

    async def decide_plan(self, plan_id: int, accept: bool, actor_name: str) -> str:
        changed = await self.repo.set_plan_status(plan_id, "active" if accept else "discarded")
        plan = await self.repo.get_plan(plan_id)
        if plan is None:
            return "Черновик не найден."
        body = fmt.plan_html(plan, self.tz, "План питания")
        if not changed:
            return body + "\n<i>Этот черновик уже обработан.</i>"
        if accept:
            return body + f"\n✅ Сохранён как действующий ({escape(actor_name)})."
        return body + f"\n❌ Отменён ({escape(actor_name)})."

    # ---------- напоминания ----------

    async def list_reminders(self) -> Reply:
        items = await self.repo.pending_reminders()
        if not items:
            return Reply("Активных напоминаний нет. Поставить: «следующая симпарика 12.02» или «напомни через "
                         "3 месяца дать таблетку от клещей».")
        lines = ["<b>Напоминания</b>"]
        for r in items:
            note = f" — {escape(r.note)}" if r.note else ""
            lines.append(f"• {r.due_date:%d.%m.%Y}: {escape(r.item)}{note} <code>R{r.id}</code>")
        lines.append(f"<i>Напоминаю в {self.remind_at:%H:%M} в день приёма и потом ежедневно, пока не отметят. "
                     "Отменить: /unremind номер.</i>")
        return Reply("\n".join(lines))

    async def cancel_reminder(self, reminder_id: int, actor_name: str) -> Reply:
        r = await self.repo.close_reminder(self.repo.pool, reminder_id, "cancelled", by_name=actor_name)
        if r is None:
            return Reply(f"Напоминание R{reminder_id} не найдено или уже закрыто.")
        return Reply(f"🗑 Напоминание отменено: {escape(r.item)} ({r.due_date:%d.%m.%Y}).")

    async def due_reminders(self) -> list[Reminder]:
        """Напоминания, которые пора отправить: наступил срок и сегодня ещё не напоминали (повтор раз в сутки)."""
        now = self.clock()
        due = []
        for r in await self.repo.pending_reminders():
            moment = datetime.combine(r.due_date, self.remind_at, tzinfo=self.tz)
            if now < moment:
                continue
            if r.last_notified_at is not None and now - r.last_notified_at < timedelta(hours=23):
                continue
            due.append(r)
        return due

    def reminder_message(self, r: Reminder) -> Reply:
        today = self.clock().astimezone(self.tz).date()
        late = (today - r.due_date).days
        when = "сегодня" if late <= 0 else f"было на {r.due_date:%d.%m.%Y}, просрочено на {late} дн."
        lines = [f"⏰ Пора дать: <b>{escape(r.item)}</b> ({when})"]
        if r.note:
            lines.append(escape(r.note))
        if r.notify_count:
            lines.append(f"<i>Напоминание №{r.notify_count + 1}</i>")
        return Reply("\n".join(lines),
                     buttons=[("✅ Дали", f"rem:done:{r.id}"), ("🗑 Не нужно", f"rem:cancel:{r.id}")])

    async def reminder_done(self, reminder_id: int, *, chat_id: int, bot_message_id: int,
                            actor_id: int, actor_name: str) -> str:
        """Кнопка «Дали»: записывает приём в дневник и закрывает напоминание."""
        r = await self.repo.get_reminder(reminder_id)
        if r is None or r.status != "pending":
            return "Это напоминание уже закрыто."
        now = self.clock()
        source_id, _ = await self.repo.upsert_source(
            chat_id=chat_id, tg_message_id=bot_message_id, author_id=actor_id, author_name=actor_name,
            kind="text", sent_at=now)
        await self.repo.set_source_text(source_id, f"Кнопка «Дали» в напоминании R{r.id}: {r.item}")
        plan = await self.repo.plan_at(now)
        plan_item = next((it.id for it in (plan.items if plan else [])
                          if it.kind in ("medication", "supplement") and it.name.lower() == r.item.lower()), None)
        async with self.repo.pool.acquire() as conn, conn.transaction():
            closed = await self.repo.close_reminder(conn, r.id, "done", by_name=actor_name)
            if closed is None:
                return "Это напоминание уже закрыто."
            ev = await self.repo.insert_event(conn, source_id, actor_id, actor_name, NormalizedEvent(
                category="medication", occurred_at=now, time_approximate=False, present=True, item=r.item,
                plan_item_id=plan_item, amount_value=None, amount_unit=None, amount_text=None, eaten_fraction=None,
                stool_consistency=None, appetite_level=None, details=None, source_quote="кнопка «Дали»"))
            await conn.execute("UPDATE reminders SET closed_event_id = $2 WHERE id = $1", r.id, ev.id)
        await self.repo.mark_processed(source_id, None)
        return (f"✅ {escape(r.item)}: дали — {escape(actor_name)}, {self._when(now)}. Запись <code>#{ev.id}</code>.\n"
                f"<i>Когда следующий раз? Напишите, например: «следующая {escape(r.item.lower())} через 3 месяца».</i>")
