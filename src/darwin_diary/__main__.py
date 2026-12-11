from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from openai import AsyncOpenAI

from .bot import COMMANDS, build_router, reminder_loop
from .config import Settings
from .db import create_pool, migrate
from .llm import OpenAILLM
from .repo import Repo
from .service import Diary

log = logging.getLogger("darwin_diary")


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # не пишем URL запросов в лог
    settings = Settings.from_env()
    if not settings.allowed_user_ids:
        log.warning("ALLOWED_USER_IDS пуст: бот ответит только на /whoami. Добавьте ID и перезапустите.")

    pool = await create_pool(settings.database_url)
    try:
        await migrate(pool)
        llm = OpenAILLM(
            AsyncOpenAI(api_key=settings.openai_api_key, timeout=90, max_retries=2),
            model=settings.openai_model,
            transcribe_model=settings.openai_transcribe_model,
            dog_name=settings.dog_name,
            tz_name=str(settings.tz),
        )
        diary = Diary(Repo(pool), llm, tz=settings.tz, dog_name=settings.dog_name,
                      report_llm_summary=settings.report_llm_summary, remind_at=settings.remind_at)
        bot = Bot(settings.telegram_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        dp = Dispatcher()
        dp.include_router(build_router(diary, settings.allowed_user_ids, settings.diary_chat_id,
                                       settings.diary_thread_id, settings.author_names))
        try:
            await bot.set_my_commands(COMMANDS)
            me = await bot.get_me()
            log.info("Бот @%s запущен", me.username)
            reminders = None
            if settings.diary_chat_id is not None:
                reminders = asyncio.create_task(
                    reminder_loop(bot, diary, settings.diary_chat_id, settings.diary_thread_id))
            else:
                log.warning("DIARY_CHAT_ID не задан: напоминания отправлять некуда")
            try:
                await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
            finally:
                if reminders is not None:
                    reminders.cancel()
        finally:
            await bot.session.close()
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
