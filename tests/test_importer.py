from __future__ import annotations

import json
from datetime import datetime

from darwin_diary.importer import import_history, load_export

from .conftest import TZ, ev, incoming, parsed

CHAT = -1001234567890
BOT = 900000001


def ts(day, hour):
    return str(int(datetime(2026, 11, day, hour, 0, tzinfo=TZ).timestamp()))


def make_export(tmp_path, with_voice_file=True):
    (tmp_path / "voice_messages").mkdir()
    if with_voice_file:
        (tmp_path / "voice_messages" / "a.ogg").write_bytes(b"OggS")
    msgs = [
        {"id": 419, "type": "service", "action": "topic_created", "title": "Дарвин", "date_unixtime": ts(1, 8)},
        {"id": 420, "type": "message", "from": "Анна", "from_id": "user1", "reply_to_message_id": 419,
         "date_unixtime": ts(1, 9), "text": ["покормила ", {"type": "bold", "text": "120 г"}]},
        {"id": 421, "type": "message", "from": "Анна", "from_id": "user1", "reply_to_message_id": 5,
         "date_unixtime": ts(1, 10), "text": "это из топика покупок"},
        {"id": 422, "type": "message", "from": "Пётр", "from_id": "user2", "reply_to_message_id": 420,
         "date_unixtime": ts(1, 11), "text": "не 120, а 100"},  # ответ внутри топика
        {"id": 423, "type": "message", "from": "Пётр", "from_id": "user2", "reply_to_message_id": 419,
         "date_unixtime": ts(2, 9), "text": "", "media_type": "voice_message",
         "file": "voice_messages/a.ogg" if with_voice_file else "(File not included. Change data exporting settings to download.)"},
        {"id": 424, "type": "message", "from": "Бот", "from_id": f"user{BOT}", "reply_to_message_id": 419,
         "date_unixtime": ts(2, 9), "text": "✅ Записано"},
        {"id": 425, "type": "message", "from": "Анна", "from_id": "user1", "reply_to_message_id": 419,
         "date_unixtime": ts(2, 10), "text": "/report"},
        {"id": 426, "type": "message", "from": "Анна", "from_id": "user1", "reply_to_message_id": 419,
         "date_unixtime": ts(3, 9), "text": "теперь даём 150 г два раза в день"},
    ]
    p = tmp_path / "result.json"
    p.write_text(json.dumps({"name": "Семья", "type": "private_supergroup", "id": 1234567890, "messages": msgs},
                            ensure_ascii=False), encoding="utf-8")
    return p


def test_load_export_filters_topic_bot_and_commands(tmp_path):
    history, stats = load_export(make_export(tmp_path), chat_id=CHAT, thread_id=419, skip_user_ids={BOT},
                                 only_user_ids={1, 2})
    assert [h.tg_id for h in history] == [420, 422, 423, 426]
    assert history[0].text == "покормила 120 г" and history[2].voice_path is not None
    assert stats["другие топики"] == 1 and stats["сообщения бота"] == 1 and stats["команды"] == 1


def test_wrong_chat_is_rejected(tmp_path):
    import pytest

    from darwin_diary.importer import ExportError

    with pytest.raises(ExportError):
        load_export(make_export(tmp_path), chat_id=-100555, thread_id=419, skip_user_ids=set(), only_user_ids=set())


async def test_import_runs_through_parser_and_is_idempotent(tmp_path, diary, llm, pool):
    history, _ = load_export(make_export(tmp_path), chat_id=CHAT, thread_id=419, skip_user_ids={BOT},
                             only_user_ids={1, 2})
    # сообщение 420 бот уже обработал вживую — импорт его не трогает
    llm.parse_results.append(parsed(ev("feeding", amount_value=120, amount_unit="g", eaten_fraction=1)))
    live = incoming("покормила 120 г", at=history[0].sent_at, tg_id=420)
    live.chat_id = CHAT
    await diary.handle_message(live)
    [fed] = await diary.repo.recent_events(5)

    llm.transcripts.append("стул нормальный")
    llm.parse_results.extend([
        parsed(changes=[]),  # 422 — в тесте модель не нашла изменений
        parsed(ev("stool", stool_consistency="formed")),  # 423 голосовое
        parsed(intent="plan"),  # 426 — про план, не применяется автоматически
    ])
    result, questions, skipped = await import_history(diary, diary.repo, history, CHAT, TZ)
    assert result["уже были в дневнике"] == 1 and result["обработано"] == 1
    assert result["без записей для дневника"] == 1 and result["про план/отчёт — не применялись"] == 1
    assert skipped and "150 г" in skipped[0]
    # контекст исторического сообщения — события вокруг его даты, включая живую запись
    assert any(e["id"] == fed.id for e in llm.contexts[1]["recent_events"])
    assert await pool.fetchval("SELECT count(*) FROM plan_versions") == 0

    again, _, _ = await import_history(diary, diary.repo, history, CHAT, TZ)
    assert again["уже были в дневнике"] == 4

    n_src, n_ev = await diary.repo.undo_import()
    assert (n_src, n_ev) == (3, 1)
    assert [e.id for e in await diary.repo.recent_events(10)] == [fed.id]  # живые записи остались


def test_voice_without_file_is_reported(tmp_path):
    history, _ = load_export(make_export(tmp_path, with_voice_file=False), chat_id=CHAT, thread_id=419,
                             skip_user_ids={BOT}, only_user_ids={1, 2})
    assert [h.tg_id for h in history if h.voice_missing] == [423]


async def test_import_stops_when_openai_has_no_credits(tmp_path, diary, llm):
    from .test_service import NO_CREDITS

    history, _ = load_export(make_export(tmp_path), chat_id=CHAT, thread_id=419, skip_user_ids={BOT},
                             only_user_ids={1, 2})
    llm.parse_results.extend([parsed(ev("feeding", eaten_fraction=1)), NO_CREDITS])
    result, _, _ = await import_history(diary, diary.repo, history, CHAT, TZ)
    assert result["обработано"] == 1 and result["ошибки (запустите импорт ещё раз)"] == 1
    assert any(k.startswith("импорт остановлен") and "закончились средства" in k for k in result)
    assert len(llm.contexts) == 2  # после ошибки квоты остальные сообщения не отправлялись
