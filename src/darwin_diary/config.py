from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import time
from zoneinfo import ZoneInfo


class ConfigError(RuntimeError):
    pass


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"Не задана переменная окружения {name}")
    return value


def _parse_ids(raw: str) -> frozenset[int]:
    ids = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part:
            try:
                ids.add(int(part))
            except ValueError as exc:
                raise ConfigError(f"ALLOWED_USER_IDS: «{part}» не число") from exc
    return frozenset(ids)


def _parse_names(raw: str) -> dict[int, str]:
    """AUTHOR_NAMES=1002:Маша,1001:Олег — как подписывать авторов в дневнике."""
    names = {}
    for part in raw.split(","):
        if not part.strip():
            continue
        uid, sep, name = part.partition(":")
        if not sep or not uid.strip().isdigit() or not name.strip():
            raise ConfigError(f"AUTHOR_NAMES: «{part.strip()}» — нужен формат id:Имя")
        names[int(uid)] = name.strip()
    return names


def _parse_time(raw: str) -> time:
    try:
        return time.fromisoformat(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"REMIND_TIME: «{raw}» — нужен формат ЧЧ:ММ") from exc


def _optional_int(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name}: «{raw}» не число") from exc


@dataclass(frozen=True)
class Settings:
    telegram_token: str
    openai_api_key: str
    database_url: str
    allowed_user_ids: frozenset[int]
    tz: ZoneInfo
    dog_name: str = "Дарвин"
    openai_model: str = "gpt-5.4-mini"
    openai_transcribe_model: str = "gpt-4o-transcribe"
    report_llm_summary: bool = True
    diary_chat_id: int | None = None
    diary_thread_id: int | None = None
    author_names: dict[int, str] = field(default_factory=dict)
    remind_at: time = time(10, 0)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            telegram_token=_required("TELEGRAM_BOT_TOKEN"),
            openai_api_key=_required("OPENAI_API_KEY"),
            database_url=_required("DATABASE_URL"),
            allowed_user_ids=_parse_ids(os.environ.get("ALLOWED_USER_IDS", "")),
            tz=ZoneInfo(os.environ.get("TZ_NAME", "Europe/Moscow")),
            dog_name=os.environ.get("DOG_NAME", "Дарвин"),
            openai_model=os.environ.get("OPENAI_MODEL", "gpt-5.4-mini"),
            openai_transcribe_model=os.environ.get("OPENAI_TRANSCRIBE_MODEL", "gpt-4o-transcribe"),
            report_llm_summary=os.environ.get("REPORT_LLM_SUMMARY", "true").lower() in ("1", "true", "yes"),
            diary_chat_id=_optional_int("DIARY_CHAT_ID"),
            diary_thread_id=_optional_int("DIARY_THREAD_ID"),
            author_names=_parse_names(os.environ.get("AUTHOR_NAMES", "")),
            remind_at=_parse_time(os.environ.get("REMIND_TIME", "10:00")),
        )
