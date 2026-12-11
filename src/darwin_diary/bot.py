from __future__ import annotations

import asyncio
import io
import logging

from aiogram import Bot, F, Router
from aiogram.enums import ChatAction, ChatType
from aiogram.filters import BaseFilter, Command, CommandObject
from aiogram.types import User
from aiogram.types import (
    BotCommand, BufferedInputFile, CallbackQuery, ErrorEvent, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

from .service import Diary, Incoming, Reply

log = logging.getLogger(__name__)
TG_LIMIT = 4000

HELP = """\
<b>Дневник питания и самочувствия</b>
Пишите в чат текстом или голосом, как удобно: что и сколько съел, лакомства, стул, газики, рвота, аппетит, \
поведение, лекарства. Можно задним числом: «вчера в 21:00 дали два кусочка сыра».
Бот подтверждает запись. Чтобы исправить — ответьте на подтверждение («не 120, а 100 г», «это было вчера», \
«удали»). Если отредактировать своё сообщение, записи из него тоже обновятся.

/today — что было сегодня и кто кормил
/history [N] — последние записи с номерами
/del N — удалить запись #N
/plan — текущий план; /plan текст — задать или изменить план
/report [сегодня|вчера|неделя|месяц|ГГГГ-ММ-ДД ГГГГ-ММ-ДД] — отчёт
/reminders — напоминания; /unremind N — отменить
Напоминание ставится словами: «дали симпарику, следующая 12.02» или «следующая через 3 месяца». \
В нужный день бот напишет сюда и будет повторять ежедневно, пока не нажмут «Дали».
/whoami — ваш Telegram ID (для настройки доступа)

Отчёт можно попросить и словами: «отчёт за неделю».
Бот ведёт наблюдения и не ставит диагнозов.
"""

COMMANDS = [
    BotCommand(command="today", description="Сегодня: кто кормил и что было"),
    BotCommand(command="report", description="Отчёт: неделя, месяц, даты"),
    BotCommand(command="history", description="Последние записи"),
    BotCommand(command="plan", description="План питания"),
    BotCommand(command="del", description="Удалить запись по номеру"),
    BotCommand(command="reminders", description="Напоминания о лекарствах"),
    BotCommand(command="help", description="Как пользоваться"),
]


class Allowed(BaseFilter):
    """Пускает только хозяев и, если задано, только из нужного чата и топика (личка с ботом разрешена всегда)."""

    def __init__(self, user_ids: frozenset[int], chat_id: int | None = None, thread_id: int | None = None):
        self.user_ids = user_ids
        self.chat_id = chat_id
        self.thread_id = thread_id

    def place_ok(self, message: Message) -> bool:
        if message.chat.type == ChatType.PRIVATE:
            return True
        if self.chat_id is not None and message.chat.id != self.chat_id:
            return False
        if self.thread_id is not None:
            return bool(message.is_topic_message) and message.message_thread_id == self.thread_id
        return True

    async def __call__(self, event: Message | CallbackQuery) -> bool:
        user = event.from_user
        if user is None or user.id not in self.user_ids:
            return False
        message = event.message if isinstance(event, CallbackQuery) else event
        return not isinstance(message, Message) or self.place_ok(message)


async def typing(message: Message) -> None:
    assert message.bot is not None
    await message.bot.send_chat_action(
        message.chat.id, ChatAction.TYPING,
        message_thread_id=message.message_thread_id if message.is_topic_message else None,
    )


def _chunks(text: str) -> list[str]:
    if len(text) <= TG_LIMIT:
        return [text]
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > TG_LIMIT and cur:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    if cur:
        parts.append(cur)
    return parts


async def send_reply(message: Message, reply: Reply | None, diary: Diary) -> None:
    if reply is None:
        return
    markup = _keyboard(reply.buttons)
    chunks = _chunks(reply.text)
    for i, chunk in enumerate(chunks):
        sent = await message.reply(chunk, reply_markup=markup if i == len(chunks) - 1 else None)
        if reply.source_id is not None:
            await diary.repo.add_bot_reply(message.chat.id, sent.message_id, reply.source_id)
    if reply.document:
        await message.reply_document(
            BufferedInputFile(reply.document.data, filename=reply.document.filename),
            caption=reply.document.caption,
        )


def display_name(user: User, names: dict[int, str]) -> str:
    return names.get(user.id) or user.full_name or user.username or str(user.id)


def _keyboard(buttons: list[tuple[str, str]]) -> InlineKeyboardMarkup | None:
    if not buttons:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in buttons]])


def _incoming(message: Message, bot_id: int, kind: str, text: str | None, voice: bytes | None = None,
              names: dict[int, str] | None = None) -> Incoming:
    reply_to = message.reply_to_message
    reply_to_bot = reply_to.message_id if reply_to and reply_to.from_user and reply_to.from_user.id == bot_id else None
    user = message.from_user
    assert user is not None
    return Incoming(
        chat_id=message.chat.id,
        tg_message_id=message.message_id,
        author_id=user.id,
        author_name=display_name(user, names or {}),
        kind=kind,
        sent_at=message.date,
        is_private=message.chat.type == ChatType.PRIVATE,
        reply_to_bot_message_id=reply_to_bot,
        text=text,
        voice=voice,
    )


def build_router(
    diary: Diary, allowed_user_ids: frozenset[int], diary_chat_id: int | None = None,
    diary_thread_id: int | None = None, author_names: dict[int, str] | None = None,
) -> Router:
    names = author_names or {}
    router = Router()
    allowed = Allowed(allowed_user_ids, diary_chat_id, diary_thread_id)

    @router.message(Command("whoami"))
    async def whoami(message: Message) -> None:
        user = message.from_user
        if user is None:
            return
        status = "есть доступ" if user.id in allowed_user_ids else "доступа нет — добавьте ID в ALLOWED_USER_IDS"
        lines = [f"Ваш Telegram ID: <code>{user.id}</code> ({status}).",
                 f"ID этого чата: <code>{message.chat.id}</code>."]
        if message.is_topic_message:
            lines.append(f"ID этого топика: <code>{message.message_thread_id}</code>.")
        if message.chat.type != ChatType.PRIVATE:
            here = "да" if allowed.place_ok(message) else "нет"
            lines.append(f"Дневник ведётся здесь: {here}.")
        await message.reply("\n".join(lines))

    @router.message(Command("start", "help"), allowed)
    async def help_(message: Message) -> None:
        await message.reply(HELP)

    @router.message(Command("today"), allowed)
    async def today(message: Message) -> None:
        await send_reply(message, await diary.today(), diary)

    @router.message(Command("history"), allowed)
    async def history(message: Message, command: CommandObject) -> None:
        arg = (command.args or "").strip()
        n = int(arg) if arg.isdigit() else 15
        await send_reply(message, await diary.history(n), diary)

    @router.message(Command("del"), allowed)
    async def delete(message: Message, command: CommandObject) -> None:
        arg = (command.args or "").strip().lstrip("#")
        if not arg.isdigit():
            await message.reply("Укажите номер записи: /del 123 (номера — в /history).")
            return
        user = message.from_user
        assert user is not None
        await send_reply(message, await diary.delete(int(arg), user.id, display_name(user, names)), diary)

    @router.message(Command("plan"), allowed)
    async def plan(message: Message, command: CommandObject) -> None:
        text = (command.args or "").strip()
        if not text:
            await send_reply(message, await diary.show_plan(), diary)
            return
        user = message.from_user
        assert user is not None
        await typing(message)
        await send_reply(message, await diary.plan_from_text(text, user.id, display_name(user, names)), diary)

    @router.message(Command("report"), allowed)
    async def report(message: Message, command: CommandObject) -> None:
        await typing(message)
        await send_reply(message, await diary.report_command(command.args or ""), diary)

    @router.callback_query(F.data.startswith("plan:"), allowed)
    async def plan_decision(cb: CallbackQuery) -> None:
        _, action, raw_id = (cb.data or "").split(":", 2)
        text = await diary.decide_plan(int(raw_id), action == "ok", display_name(cb.from_user, names))
        if isinstance(cb.message, Message):
            await cb.message.edit_text(text, reply_markup=None)
        await cb.answer()

    @router.message(Command("reminders"), allowed)
    async def reminders(message: Message) -> None:
        await send_reply(message, await diary.list_reminders(), diary)

    @router.message(Command("unremind"), allowed)
    async def unremind(message: Message, command: CommandObject) -> None:
        arg = (command.args or "").strip().lstrip("Rr#")
        if not arg.isdigit():
            await message.reply("Укажите номер: /unremind 3 (номера — в /reminders).")
            return
        assert message.from_user is not None
        await send_reply(message, await diary.cancel_reminder(int(arg), display_name(message.from_user, names)), diary)

    @router.callback_query(F.data.startswith("rem:"), allowed)
    async def reminder_decision(cb: CallbackQuery) -> None:
        _, action, raw_id = (cb.data or "").split(":", 2)
        who = display_name(cb.from_user, names)
        if not isinstance(cb.message, Message):
            await cb.answer("Сообщение недоступно", show_alert=True)
            return
        if action == "done":
            text = await diary.reminder_done(int(raw_id), chat_id=cb.message.chat.id,
                                             bot_message_id=cb.message.message_id, actor_id=cb.from_user.id,
                                             actor_name=who)
        else:
            text = (await diary.cancel_reminder(int(raw_id), who)).text
        await cb.message.edit_text(text, reply_markup=None)
        await cb.answer()

    @router.callback_query(F.data.startswith("plan:") | F.data.startswith("rem:"))
    async def plan_denied(cb: CallbackQuery) -> None:
        await cb.answer("Нет доступа", show_alert=True)

    @router.message(F.text & ~F.text.startswith("/"), allowed)
    async def text_message(message: Message) -> None:
        assert message.bot is not None
        await typing(message)
        await send_reply(message, await diary.handle_message(_incoming(message, message.bot.id, "text", message.text, names=names)),
                         diary)

    @router.message(F.voice | F.audio, allowed)
    async def voice_message(message: Message) -> None:
        bot: Bot | None = message.bot
        assert bot is not None
        await typing(message)
        media = message.voice or message.audio
        buf = io.BytesIO()
        await bot.download(media, destination=buf)
        inc = _incoming(message, bot.id, "voice", None, buf.getvalue(), names=names)
        await send_reply(message, await diary.handle_message(inc), diary)

    @router.edited_message(F.text & ~F.text.startswith("/"), allowed)
    async def edited(message: Message) -> None:
        assert message.bot is not None
        inc = _incoming(message, message.bot.id, "text", message.text, names=names)
        await send_reply(message, await diary.handle_edit(inc), diary)

    @router.error()
    async def on_error(event: ErrorEvent) -> None:
        log.error("Ошибка обработки апдейта %s", event.update.update_id, exc_info=event.exception)
        msg = event.update.message or event.update.edited_message
        if msg is not None:
            try:
                await msg.reply("⚠️ Внутренняя ошибка, запись могла не сохраниться. Проверьте /history.")
            except Exception:
                log.warning("Не удалось сообщить об ошибке в чат", exc_info=True)

    @router.message(Command("start", "help"))
    async def no_access(message: Message) -> None:
        await message.reply("Здесь дневник не ведётся или у вас нет доступа. Подробности — /whoami.")

    return router


async def reminder_loop(bot: Bot, diary: Diary, chat_id: int, thread_id: int | None, interval: float = 60) -> None:
    """Раз в минуту отправляет наступившие напоминания в топик дневника."""
    while True:
        try:
            for r in await diary.due_reminders():
                msg = diary.reminder_message(r)
                await bot.send_message(chat_id, msg.text, message_thread_id=thread_id,
                                       reply_markup=_keyboard(msg.buttons))
                await diary.repo.mark_reminder_notified(r.id, diary.clock())
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ошибка отправки напоминаний")
        await asyncio.sleep(interval)
