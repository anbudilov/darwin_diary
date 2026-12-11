"""Импорт истории топика из экспорта Telegram Desktop (JSON) в дневник.

Каждое старое сообщение проходит тот же разбор, что и живое, с исходными датой и автором.
Уже обработанные ботом сообщения повторно не записываются. Повторный запуск безопасен.

    python -m darwin_diary.importer /import/result.json --dry-run   # только посмотреть, что будет загружено
    python -m darwin_diary.importer /import/result.json             # загрузить
    python -m darwin_diary.importer --undo                          # удалить всё загруженное импортом
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("darwin_diary.importer")

_NO_FILE_MARK = "("  # экспорт пишет «(File not included...)» вместо пути, если файл не выгружен


@dataclass
class HistoryMessage:
    tg_id: int
    author_id: int
    author_name: str
    sent_at: datetime
    text: str
    voice_path: Path | None
    voice_missing: bool


class ExportError(ValueError):
    pass


def _text(raw: Any) -> str:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        return "".join(p if isinstance(p, str) else str(p.get("text", "")) for p in raw)
    return ""


def _in_thread(msg: dict[str, Any], by_id: dict[int, dict[str, Any]], thread_id: int) -> bool:
    seen = 0
    cur = msg
    while seen < 10_000:
        parent = cur.get("reply_to_message_id")
        if parent is None:
            return False
        if parent == thread_id:
            return True
        nxt = by_id.get(parent)
        if nxt is None:
            return False
        cur, seen = nxt, seen + 1
    return False


def load_export(
    path: Path, *, chat_id: int, thread_id: int | None, skip_user_ids: set[int], only_user_ids: set[int]
) -> tuple[list[HistoryMessage], Counter]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if "messages" not in data:
        raise ExportError("в файле нет списка messages — нужен экспорт одного чата (Export chat history → JSON)")
    export_id = data.get("id")
    if export_id is not None and not str(abs(chat_id)).endswith(str(export_id)):
        raise ExportError(f"экспорт чата {export_id}, а дневник ведётся в {chat_id} — это другой чат")

    by_id = {m["id"]: m for m in data["messages"] if isinstance(m.get("id"), int)}
    stats: Counter = Counter()
    out: list[HistoryMessage] = []
    for m in data["messages"]:
        if m.get("type") != "message":
            continue
        if thread_id is not None and not _in_thread(m, by_id, thread_id):
            stats["другие топики"] += 1
            continue
        from_id = str(m.get("from_id", ""))
        if not from_id.startswith("user"):
            stats["не от пользователя"] += 1
            continue
        author_id = int(from_id[4:])
        if author_id in skip_user_ids:
            stats["сообщения бота"] += 1
            continue
        if only_user_ids and author_id not in only_user_ids:
            stats["авторы не из ALLOWED_USER_IDS"] += 1
            continue
        text = _text(m.get("text")).strip()
        if text.startswith("/"):
            stats["команды"] += 1
            continue
        voice_path, voice_missing = None, False
        if m.get("media_type") in ("voice_message", "audio_file", "video_message"):
            f = str(m.get("file", ""))
            if f and not f.startswith(_NO_FILE_MARK) and (path.parent / f).is_file():
                voice_path = path.parent / f
            elif not text:
                voice_missing = True
        if not text and voice_path is None and not voice_missing:
            stats["без текста (фото, стикеры)"] += 1
            continue
        out.append(HistoryMessage(
            tg_id=m["id"], author_id=author_id, author_name=str(m.get("from") or author_id),
            sent_at=datetime.fromtimestamp(int(m["date_unixtime"]), tz=timezone.utc),
            text=text, voice_path=voice_path, voice_missing=voice_missing,
        ))
    out.sort(key=lambda h: (h.sent_at, h.tg_id))
    return out, stats


def describe(history: list[HistoryMessage], stats: Counter, tz) -> str:
    lines = [f"К загрузке: {len(history)} сообщений"]
    if history:
        lines.append(f"Период: {history[0].sent_at.astimezone(tz):%d.%m.%Y} – {history[-1].sent_at.astimezone(tz):%d.%m.%Y}")
        authors = Counter(h.author_name for h in history)
        lines.append("Авторы: " + ", ".join(f"{a} — {c}" for a, c in authors.most_common()))
        voices = sum(1 for h in history if h.voice_path)
        lines.append(f"Голосовых с файлом (будут расшифрованы): {voices}")
    missing = [h for h in history if h.voice_missing]
    if missing:
        lines.append(f"Голосовых БЕЗ файла (пропустятся; включите в экспорте «Голосовые сообщения»): {len(missing)}")
    for k, v in stats.most_common():
        lines.append(f"Пропущено — {k}: {v}")
    for h in history[:5]:
        lines.append(f"  пример: {h.sent_at.astimezone(tz):%d.%m %H:%M} {h.author_name}: "
                     f"{(h.text or '[голосовое]')[:80]}")
    return "\n".join(lines)


async def import_history(diary, repo, history: list[HistoryMessage], chat_id: int, tz):
    """Прогоняет старые сообщения через обычный разбор. Возвращает (итоги, вопросы, сообщения про план/отчёт)."""
    from .service import Incoming

    result: Counter = Counter()
    questions: list[str] = []
    skipped: list[str] = []
    for i, h in enumerate(history, 1):
        if h.voice_missing:
            result["голосовые без файла"] += 1
            continue
        inc = Incoming(
            chat_id=chat_id, tg_message_id=h.tg_id, author_id=h.author_id,
            author_name=h.author_name, kind="voice" if h.voice_path and not h.text else "text",
            sent_at=h.sent_at, text=h.text or None,
            voice=h.voice_path.read_bytes() if h.voice_path and not h.text else None, historical=True,
        )
        when = f"{h.sent_at.astimezone(tz):%d.%m %H:%M} {h.author_name}"
        existing = await repo.get_source_by_tg(chat_id, h.tg_id)
        if existing is not None and existing["processed_at"] is not None:
            result["уже были в дневнике"] += 1
            continue
        reply = await diary.handle_message(inc)
        src = await repo.get_source_by_tg(chat_id, h.tg_id)
        if src is not None:
            await repo.mark_imported(src["id"])
        if reply is None:
            result["без записей для дневника"] += 1
        elif reply.failed:
            result["ошибки (запустите импорт ещё раз)"] += 1
            if reply.error_kind in ("quota", "auth"):
                # дальше все запросы будут падать так же — останавливаемся, повторный запуск продолжит
                result[f"импорт остановлен: {reply.text.removeprefix('⚠️ ').strip()}"] += 1
                break
        elif reply.skipped_intent:
            skipped.append(f"{when}: {h.text[:120]}")
            result["про план/отчёт — не применялись"] += 1
        else:
            result["обработано"] += 1
        if reply is not None and reply.question:
            questions.append(f"{when}: {reply.question}")
        if i % 20 == 0:
            print(f"… {i}/{len(history)}")
    return result, questions, skipped


async def run(args: argparse.Namespace) -> int:
    from openai import AsyncOpenAI

    from .config import Settings
    from .db import create_pool, migrate
    from .llm import OpenAILLM
    from .repo import Repo
    from .service import Diary

    settings = Settings.from_env()
    if settings.diary_chat_id is None:
        print("Задайте DIARY_CHAT_ID: импорт привязывает историю к чату дневника.")
        return 2

    if not args.undo:
        bot_id = int(settings.telegram_token.split(":", 1)[0])
        history, stats = load_export(
            Path(args.export), chat_id=settings.diary_chat_id,
            thread_id=None if args.all_topics else settings.diary_thread_id,
            skip_user_ids={bot_id}, only_user_ids=set(settings.allowed_user_ids),
        )
        print(describe(history, stats, settings.tz))
        if args.dry_run:
            return 0

    pool = await create_pool(settings.database_url)
    try:
        await migrate(pool)
        repo = Repo(pool)
        if args.undo:
            n_src, n_ev = await repo.undo_import()
            print(f"Удалено импортированных сообщений: {n_src}, записей: {n_ev}")
            return 0
        llm = OpenAILLM(AsyncOpenAI(api_key=settings.openai_api_key, timeout=90, max_retries=3),
                        model=settings.openai_model, transcribe_model=settings.openai_transcribe_model,
                        dog_name=settings.dog_name, tz_name=str(settings.tz))
        diary = Diary(repo, llm, tz=settings.tz, dog_name=settings.dog_name)
        result, questions, skipped = await import_history(diary, repo, history, settings.diary_chat_id, settings.tz)
        n_events = await pool.fetchval(
            "SELECT count(*) FROM events e JOIN source_messages s ON s.id = e.source_message_id "
            "WHERE s.imported_at IS NOT NULL AND e.deleted_at IS NULL")
        print("Итог: " + ", ".join(f"{k}: {v}" for k, v in result.items()))
        print(f"Записей в дневнике из импорта: {n_events}")
        if questions:
            print("\nНеоднозначные места (проверьте и при необходимости поправьте в чате):")
            print("\n".join(f"  {q}" for q in questions))
        if skipped:
            print("\nСообщения про план или отчёт — не применялись автоматически (план задаётся через /plan):")
            print("\n".join(f"  {s}" for s in skipped))
        return 0
    finally:
        await pool.close()


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(description="Импорт истории топика из экспорта Telegram Desktop (result.json)")
    p.add_argument("export", nargs="?", help="путь к result.json")
    p.add_argument("--dry-run", action="store_true", help="только показать, что будет загружено")
    p.add_argument("--all-topics", action="store_true", help="не фильтровать по DIARY_THREAD_ID")
    p.add_argument("--undo", action="store_true", help="удалить всё, что было загружено импортом")
    args = p.parse_args()
    if not args.undo and not args.export:
        p.error("укажите путь к result.json")
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
