from __future__ import annotations

import json
import logging
from typing import Any, Protocol, TypeVar

from openai import AsyncOpenAI
from pydantic import BaseModel

from .models import ParseResult, PlanDraft, ReportSummary, strict_json_schema

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


class LLMError(RuntimeError):
    pass


_ERROR_REASONS = {
    "quota": "на счёте OpenAI API закончились средства. Пополните баланс (platform.openai.com → Settings → "
             "Billing) и отправьте сообщение ещё раз",
    "auth": "ключ OpenAI недействителен — проверьте OPENAI_API_KEY на сервере",
    "rate": "OpenAI временно ограничил запросы — повторите через минуту",
}


def llm_error_kind(exc: BaseException) -> str | None:
    """Известная причина отказа OpenAI по атрибутам исключения SDK; None — неожиданная ошибка."""
    status = getattr(exc, "status_code", None)
    code = getattr(exc, "code", None)
    text = str(exc).lower()
    if code == "insufficient_quota" or (status == 429 and ("credit" in text or "quota" in text)):
        return "quota"
    if status == 401:
        return "auth"
    if status == 429:
        return "rate"
    return None


def log_llm_error(logger: logging.Logger, exc: BaseException, what: str) -> str | None:
    """Пишет в лог одну строку для известных причин и трейсбек для неожиданных. Возвращает вид ошибки."""
    kind = llm_error_kind(exc)
    if kind:
        logger.error("%s: OpenAI отказал (%s): %s", what, kind, str(exc)[:200])
    else:
        logger.error("%s", what, exc_info=exc)
    return kind


def llm_error_text(kind: str | None, action: str, fallback: str) -> str:
    """Текст для чата: «⚠️ Не получилось <action>: <причина>.» или исходный текст для прочих ошибок."""
    if kind in _ERROR_REASONS:
        return f"⚠️ Не получилось {action}: {_ERROR_REASONS[kind]}."
    return fallback


class DiaryLLM(Protocol):
    async def transcribe(self, data: bytes, filename: str) -> str: ...
    async def parse_message(self, context: dict[str, Any]) -> ParseResult: ...
    async def parse_plan(self, context: dict[str, Any]) -> PlanDraft: ...
    async def summarize_report(self, facts: dict[str, Any]) -> str: ...


PARSE_SYSTEM = """\
Ты разбираешь сообщения общего семейного дневника собаки по кличке {dog}. Пишут хозяева в Telegram, \
свободным текстом или голосом (тогда текст — расшифровка, возможны ошибки распознавания). \
Твоя задача — превратить сообщение в структурированные события. Ты не ставишь диагнозов и не даёшь советов.

Определи intent:
- "diary" — сообщение о том, что собака съела/получила, о стуле, газах, рвоте, аппетите, поведении, лекарствах, \
воде; а также исправление или уточнение ранее записанного.
- "report" — просьба показать отчёт/сводку за период. Заполни report_from и report_to (YYYY-MM-DD, локальные даты).
- "plan" — описание или изменение ПЛАНА питания (какой корм и сколько положено, расписание, ограничения, \
назначения ветеринара). Факт кормления — это diary, не plan.
- "other" — разговор, не относящийся к дневнику. Тогда new_events и changes пустые.

Правила для событий (new_events):
- Одно сообщение может содержать несколько событий — выдели каждое отдельно.
- category: feeding (основной корм/приём пищи), treat (лакомство), water, stool, gas, vomit, appetite, \
behavior (поведение, активность, самочувствие), medication (лекарства, добавки), other.
- occurred_at_local: "YYYY-MM-DD HH:MM" в часовом поясе {tz}. Если время не названо — null (тогда берётся время \
сообщения). Относительное время («утром», «вчера в 8», «час назад») переводи от времени сообщения и ставь \
time_approximate=true, если время названо неточно. Не записывай планы на будущее («вечером покормлю») как события.
- Количество: amount_value + amount_unit (используй g, ml, pcs, либо слово как сказано: «миска», «ложка»). \
amount_text — дословная фраза о количестве. НИКОГДА не придумывай количество: если не сказано — null.
- eaten_fraction (только feeding/treat): 1 — съел всё или формулировка «покормил/дал/съел» без оговорок; \
0 — отказался; доля — если сказано («съел половину» → 0.5); null — если неизвестно, съел ли (например, «насыпал»).
- present: true — событие было. false — хозяин ЯВНО сказал, что его не было («рвоты не было», «стула пока нет», \
«таблетку забыли»). Если о симптоме ничего не сказано — не создавай событие вообще.
- stool_consistency (только stool): liquid/soft/formed/hard или null. appetite_level (только appetite).
- item: название корма/лакомства/лекарства как сказано. plan_item_id: id пункта плана из plan_items, если съеденное \
явно соответствует ему; иначе null (это будет считаться «вне плана»).
- Лекарства и добавки (category medication): item — название как сказано; plan_item_id — пункт плана kind medication/supplement, если это он; amount_value/amount_unit — фактическая разовая доза (pcs для таблеток/капсул, ml, mg, «капли» и т.п.), null если доза не названа; present=false — если явно сказано, что не дали, забыли или пропустили. «Дали таблетки утром и вечером» — два отдельных события.
- details: прочие важные детали (цвет, слизь, кровь, количество раз, поведение) коротко и без интерпретаций.
- source_quote: фрагмент сообщения, из которого взято событие.

Исправления (changes):
- Если сообщение исправляет/дополняет уже записанные события (они даны в reply_to.events, edited_message.events \
или recent_events с id), верни changes: action "update" с ПОЛНЫМ новым видом события в event, либо "delete" \
(event = null). Меняй только события с id из контекста. Не дублируй исправление новым событием.
- Если сообщение отредактировано автором (edited_message), приведи события этого сообщения в соответствие \
новому тексту: изменённые — update, лишние — delete, новые — new_events.
- Если сообщение — ответ на уточняющий вопрос (reply_to.bot_question или open_questions), используй его, \
чтобы дополнить исходные события через changes или добавить недостающие.

Напоминания (reminders): если сказано, когда нужен СЛЕДУЮЩИЙ приём/процедура («следующая 12.02», «повторить через 3 месяца», «напомни дать таблетку от клещей 1 марта»), добавь напоминание: item — что дать/сделать; due_local — "YYYY-MM-DD", только если названа конкретная дата; иначе in_days или in_months — число, как сказано («через 6 недель» → in_days=42, «через 3 месяца» → in_months=3), сам дату не вычисляй; base_local — дата, от которой отсчитывать, если это не дата сообщения (например, дата приёма, о котором речь); note — уточнение. Факт приёма при этом записывай обычным событием medication.
fulfilled_reminder_ids: id из pending_reminders, которые закрывает это сообщение (дали то самое лекарство или сделали ту самую процедуру). Если не закрывает — пустой список.

clarification_question: задай ОДИН короткий вопрос только при существенной неоднозначности, без ответа на которую \
запись будет неверной (непонятно, что именно съедено, о каком событии речь, к какому дню относится). Отсутствие \
количества или точного времени — НЕ повод спрашивать: оставь null. Всё однозначное записывай сразу.
"""

PLAN_SYSTEM = """\
Ты переводишь описание плана питания собаки {dog} в структуру. Пишут хозяева; в тексте могут быть корма, \
нормы, расписание, разрешённые лакомства, лекарства и добавки, ограничения, назначения ветеринара.
Верни ПОЛНЫЙ итоговый план: если хозяин описывает только изменение («добавь», «замени», «уберите»), возьми \
current_plan и примени изменение; если описывает план целиком — замени.
- kind: food, treat (разрешённые лакомства), medication, supplement, restriction (что нельзя давать).
- amount_value/amount_unit: используй g, ml, pcs или слово как сказано. per: "serving" — количество за один раз, \
"day" — на весь день. times_per_day — сколько раз в день. Ничего не придумывай: неизвестное — null.
- schedule: время приёмов как сказано («8:00 и 19:00»). notes: условия приёма (с едой, до еды), кто назначил.
- Для лекарств и добавок amount_value — разовая доза, per="serving", times_per_day — приёмов в день.
- Длительность курса: course_days — число дней, если сказано «курс 14 дней» (не пересчитывай в дату); course_end_local — "YYYY-MM-DD", только если названа конкретная дата окончания или она уже есть у пункта в current_plan.course_end и курс не меняли. Иначе оба null.
- valid_from_local: "YYYY-MM-DD" или "YYYY-MM-DD HH:MM" в {tz}, если сказано, с какого момента план действует; \
иначе null (с текущего момента).
- general_notes: общие ограничения и назначения, не привязанные к конкретному пункту.
- clarification_question: только если без ответа план будет неверным; иначе null.
"""

REPORT_SYSTEM = """\
Ты пишешь краткое нейтральное резюме дневника наблюдений за собакой {dog} для хозяев и ветеринара. \
Используй ТОЛЬКО факты и числа из переданных данных, ничего не досчитывай и не добавляй. \
Не ставь диагнозов, не предполагай причин, не давай медицинских советов. \
Явно упомяни пробелы в данных (дни без записей, кормления без количества): отсутствие записи не означает отсутствия \
симптома. 3–6 предложений по-русски, без заголовков и списков.
"""


class OpenAILLM:
    def __init__(self, client: AsyncOpenAI, *, model: str, transcribe_model: str, dog_name: str, tz_name: str):
        self.client = client
        self.model = model
        self.transcribe_model = transcribe_model
        self.dog = dog_name
        self.tz = tz_name

    async def transcribe(self, data: bytes, filename: str) -> str:
        result = await self.client.audio.transcriptions.create(
            model=self.transcribe_model,
            file=(filename, data),
            language="ru",
            response_format="text",
            prompt=f"Дневник питания собаки {self.dog}: корм, граммы, лакомства, стул, газики, рвота, аппетит.",
        )
        text = result if isinstance(result, str) else getattr(result, "text", "")
        return text.strip()

    async def _structured(self, system: str, payload: dict[str, Any], out: type[T]) -> T:
        response = await self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False, default=str)},
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {"name": out.__name__, "strict": True, "schema": strict_json_schema(out)},
            },
        )
        message = response.choices[0].message
        if getattr(message, "refusal", None):
            raise LLMError(f"модель отказалась отвечать: {message.refusal}")
        if not message.content:
            raise LLMError("пустой ответ модели")
        try:
            return out.model_validate_json(message.content)
        except ValueError as exc:
            log.warning("Невалидный ответ модели для %s", out.__name__)
            raise LLMError("ответ модели не соответствует схеме") from exc

    async def parse_message(self, context: dict[str, Any]) -> ParseResult:
        return await self._structured(PARSE_SYSTEM.format(dog=self.dog, tz=self.tz), context, ParseResult)

    async def parse_plan(self, context: dict[str, Any]) -> PlanDraft:
        return await self._structured(PLAN_SYSTEM.format(dog=self.dog, tz=self.tz), context, PlanDraft)

    async def summarize_report(self, facts: dict[str, Any]) -> str:
        res = await self._structured(REPORT_SYSTEM.format(dog=self.dog), facts, ReportSummary)
        return res.summary.strip()
