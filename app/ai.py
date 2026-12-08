"""AI-аналіз фінансів авто через Gemini — спільний для web-адмінки й Telegram-бота.

Ланцюг:
    Neon (операції) → backend рахує цифри в SQL (facts)
    → коротке зведення + prompt (app/prompts.py) → Gemini (відповідь строго за JSON-схемою)
    → перевірка відповіді (структура + «чи не вигадані категорії»)
    → збереження в ai_analyses → React-картки / повідомлення бота

Цифри (суми за категоріями, витрати, прибуток, ціна беззбитковості) рахує backend,
а не модель: модель лише пояснює їх, тому вигадати суму не може.

Сам prompt — в app/prompts.py; тут — дані з бази, виклик Gemini, перевірка й збереження.

Ключ GEMINI_API_KEY читається тільки тут, зі змінної середовища контейнера.
У відповіді, логи й frontend він не потрапляє.
"""

import asyncio
import hashlib
import json
import logging
import os
import time
from datetime import datetime
from decimal import Decimal
from typing import Literal

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, Field
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import crud, db, prompts
from app.errors import (
    AiBadResponseError,
    AiBusyError,
    AiQuotaError,
    AiUnavailableError,
    NotFoundError,
    ValidationError,
)
from app.models import (
    EXPENSE,
    INCOME,
    PURCHASE_CATEGORY,
    SCOPE_CAR,
    SCOPE_PORTFOLIO,
    AiAnalysis,
    Car,
    Category,
    Transaction,
)
from app.prompts import MAX_ITEMS
from app.rules import kyiv_today

logger = logging.getLogger(__name__)

# Основна — gemini-3.5-flash-lite: швидка (зазвичай 2–7 с) і дешева, а для нашого аналізу її досить —
# цифри рахує backend, модель лише пояснює їх (prompt v2 перевірено саме на ній, AI_PROMPT_NOTES.md).
# gemini-3.8-flash розумніша, але на безкоштовному тарифі 08.12.2026 майже весь час була
# перевантажена (503) або відповідала 100+ с — тому вона остання запасна.
# Якщо модель перевантажена чи вичерпано ліміт — пробуємо запасні по черзі.
# Усі можна змінити в .env (GEMINI_MODEL, GEMINI_FALLBACK_MODELS), не змінюючи код.
DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FALLBACK_MODELS = "gemini-3.1-flash-lite,gemini-3.8-flash"
# Перевантаження Gemini (503) зазвичай коротке: якщо не відповіла жодна модель —
# через паузу проходимо ланцюг ще раз. Разом — не довше TOTAL_TIMEOUT_S.
ROUNDS = 2
RETRY_PAUSE_S = 3
TOTAL_TIMEOUT_S = 60
# Скільки чекати одну відповідь. Gemini отримує цей ліміт і, якщо не встигає, відповідає 504
# (тоді — наступна модель ланцюга)
PRIMARY_TIMEOUT_S = 25
FALLBACK_TIMEOUT_S = 20
# Довжина відповіді: звичайна відповідь — 300–600 токенів, запас — удвічі.
# Обрізана відповідь не пройде перевірку JSON, і спрацює наступна модель
MAX_OUTPUT_TOKENS = 1024


# ---------- Що повертає модель (JSON-схема для Gemini) ----------
#
# Це контракт LLM → backend. Обмеження «до 3» — в самій схемі (maxItems), але НЕ як перевірка
# Pydantic: інакше відповідь із 4 пунктами відкидалась би повністю, а старі збережені аналізи
# (до 5 пунктів) не читались би. Зайве просто обрізаємо в _validate.


def _max_items(n: int) -> dict:
    return {"maxItems": n}


class AiCategory(BaseModel):
    name: str = Field(description="Назва з FACTS.categories, точно як там")
    comment: str = Field(description="1 коротке речення: чому ця категорія важлива")


class AiRisk(BaseModel):
    level: Literal["high", "medium", "low"] = Field(description="Наскільки серйозний ризик")
    title: str = Field(description="Ризик, до 6 слів")
    details: str = Field(description="1 коротке речення на основі даних")


class AiAdvice(BaseModel):
    title: str = Field(description="Дія, до 6 слів")
    details: str = Field(description="1 коротке речення: що саме зробити")


class AiResult(BaseModel):
    summary: str = Field(description="Висновок, 2–3 речення")
    top_expense_categories: list[AiCategory] = Field(
        description="До 3 найважливіших категорій витрат", json_schema_extra=_max_items(MAX_ITEMS)
    )
    risks: list[AiRisk] = Field(
        description="До 3 ризиків, найсерйозніші спершу", json_schema_extra=_max_items(MAX_ITEMS)
    )
    advice: list[AiAdvice] = Field(description="До 3 конкретних дій", json_schema_extra=_max_items(MAX_ITEMS))


def _stored_result(data: dict) -> AiResult:
    """Збережена відповідь. Аналізи до prompt v2 зберігали категорії під ключем «categories»."""
    if "top_expense_categories" not in data and "categories" in data:
        data = {**data, "top_expense_categories": data["categories"]}
    return AiResult.model_validate(data)


# ---------- Що бачать React і бот ----------


class Money(BaseModel):
    uah: float
    usd: float


class CategoryView(BaseModel):
    """Категорія з поясненням моделі й сумою, порахованою backend-ом (не моделлю)."""

    name: str
    comment: str
    uah: float
    usd: float
    share: float  # частка від усіх витрат, %


class CarFact(BaseModel):
    title: str
    mileage_km: int | None = None
    sold: bool
    operations_count: int
    expenses: Money
    income: Money
    profit: Money | None
    break_even: Money | None
    has_purchase: bool
    days_in_work: int | None


class Facts(BaseModel):
    """Цифри з бази, на які спирається аналіз. Однакові ключі для авто й для всіх авто."""

    title: str
    # Пробіг авто, км (лише для аналізу одного авто; None — невідомий)
    mileage_km: int | None = None
    operations_count: int
    expenses: Money
    income: Money
    # Авто: прибуток після продажу. Усі авто: прибуток лише по проданих
    profit: Money | None = None
    # Непродане авто: мінімальна ціна продажу, щоб вийти в нуль
    break_even: Money | None = None
    has_purchase: bool = True
    sold: bool | None = None
    days_in_work: int | None = None
    cars: list[CarFact] = []
    cars_without_purchase: list[str] = []


class AnalysisView(BaseModel):
    id: int
    scope: Literal["car", "portfolio"]
    car_id: int | None
    created_at: datetime
    model: str
    # Версія prompt, якою зроблено аналіз (None — аналізи до prompt v2)
    prompt_version: str | None = None
    # Операції змінилися після аналізу — варто запустити заново
    stale: bool
    # Дані не змінилися з попереднього аналізу — повернуто збережений, без нового запиту до Gemini
    reused: bool = False
    summary: str
    categories: list[CategoryView]
    risks: list[AiRisk]
    advice: list[AiAdvice]
    facts: Facts


# ---------- Цифри з бази ----------


def _money(uah: Decimal, usd: Decimal) -> dict:
    return {"uah": float(round(uah, 2)), "usd": float(round(usd, 2))}


def build_car_data(car, rows: list) -> tuple[dict, list[dict], list]:
    """Цифри одного авто, його операції для prompt і «сирі» дані для відбитка.

    rows — (операція, категорія), нові зверху. Без запитів до бази — тому цю функцію
    можна перевіряти на вигаданих даних (app/prompt_check.py).
    """
    expenses_uah = expenses_usd = income_uah = income_usd = Decimal(0)
    by_category: dict[str, list] = {}
    sale_date = None
    for t, c in rows:
        if c.type == EXPENSE:
            expenses_uah += t.amount_uah
            expenses_usd += t.amount_usd
            agg = by_category.setdefault(c.name, [Decimal(0), Decimal(0), 0])
            agg[0] += t.amount_uah
            agg[1] += t.amount_usd
            agg[2] += 1
        elif c.type == INCOME:
            income_uah += t.amount_uah
            income_usd += t.amount_usd
            sale_date = max(sale_date, t.operation_date) if sale_date else t.operation_date

    sold = sale_date is not None
    first_date = min((t.operation_date for t, _ in rows), default=None)
    end = sale_date or kyiv_today()
    categories = [
        {
            "name": name,
            **_money(uah, usd),
            "share": float(round(uah / expenses_uah * 100, 1)) if expenses_uah else 0.0,
            "count": count,
        }
        for name, (uah, usd, count) in sorted(by_category.items(), key=lambda item: -item[1][0])
    ]
    facts = {
        "title": f"{car.brand} {car.model} {car.year}",
        "mileage_km": car.mileage,
        "sold": sold,
        "sale_date": sale_date.isoformat() if sale_date else None,
        "operations_count": len(rows),
        "first_date": first_date.isoformat() if first_date else None,
        "days_in_work": (end - first_date).days if first_date else None,
        "expenses": _money(expenses_uah, expenses_usd),
        "income": _money(income_uah, income_usd),
        "profit": _money(income_uah - expenses_uah, income_usd - expenses_usd) if sold else None,
        # Щоб вийти в нуль, авто треба продати щонайменше за суму витрат
        "break_even": _money(expenses_uah, expenses_usd) if not sold else None,
        "has_purchase": PURCHASE_CATEGORY in by_category,
        "categories": categories,
    }
    # Для prompt — лише потрібне: без валюти введення й дублів сум; які саме операції
    # показати моделі, вирішує prompts.select_operations
    operations = [
        {
            "date": t.operation_date.isoformat(),
            "type": c.type,
            "category": c.name,
            "usd": float(t.amount_usd),
            "uah": float(t.amount_uah),
            "description": t.description,
        }
        for t, c in rows
    ]
    # Пробіг — у відбитку, лише якщо заданий: так аналізи, зроблені до появи пробігу,
    # не стають «застарілими» самі собою, а зміна пробігу — стає приводом оновити аналіз
    raw = [car.id, car.brand, car.model, car.year] + ([car.mileage] if car.mileage is not None else []) + [
        [t.id, t.category_id, str(t.operation_date), str(t.amount_uah), str(t.amount_usd), t.description]
        for t, _ in rows
    ]
    return facts, operations, raw


async def _car_data(session, car: Car) -> tuple[dict, list[dict], list]:
    rows = (
        await session.execute(
            select(Transaction, Category)
            .join(Category, Category.id == Transaction.category_id)
            .where(Transaction.car_id == car.id)
            .order_by(Transaction.operation_date.desc(), Transaction.id.desc())
        )
    ).all()
    return build_car_data(car, rows)


async def _collect(session, car_id: int | None, owner_id: int | None) -> tuple[dict, list[dict], str]:
    """Дані для аналізу: facts, операції для prompt і відбиток (data_version)."""
    if car_id is not None:
        car = await crud.get_car(session, car_id, owner_id)
        if car is None:
            raise NotFoundError("Авто не знайдено.")
        facts, operations, raw = await _car_data(session, car)
    else:
        if owner_id is not None:
            cars = await crud.list_cars(session, owner_id)
        else:
            cars = list(await session.scalars(select(Car).order_by(Car.id)))
        per_car = [await _car_data(session, car) for car in cars]
        facts = portfolio_facts([f for f, _, _ in per_car])
        # Для всіх авто моделі достатньо цифр по кожному авто — без окремих операцій
        operations = []
        raw = [r for _, _, r in per_car]

    version = hashlib.sha256(json.dumps(raw, ensure_ascii=False, default=str).encode()).hexdigest()
    return facts, operations, version


def portfolio_facts(cars: list[dict]) -> dict:
    """Усі авто разом: підсумки, категорії сумарно, коротко кожне авто."""
    exp_uah = sum(Decimal(str(c["expenses"]["uah"])) for c in cars)
    exp_usd = sum(Decimal(str(c["expenses"]["usd"])) for c in cars)
    inc_uah = sum(Decimal(str(c["income"]["uah"])) for c in cars)
    inc_usd = sum(Decimal(str(c["income"]["usd"])) for c in cars)
    sold = [c for c in cars if c["sold"]]
    profit_uah = sum(Decimal(str(c["profit"]["uah"])) for c in sold)
    profit_usd = sum(Decimal(str(c["profit"]["usd"])) for c in sold)

    by_category: dict[str, list] = {}
    for car in cars:
        for cat in car["categories"]:
            agg = by_category.setdefault(cat["name"], [Decimal(0), Decimal(0), 0])
            agg[0] += Decimal(str(cat["uah"]))
            agg[1] += Decimal(str(cat["usd"]))
            agg[2] += cat["count"]
    categories = [
        {
            "name": name,
            **_money(uah, usd),
            "share": float(round(uah / exp_uah * 100, 1)) if exp_uah else 0.0,
            "count": count,
        }
        for name, (uah, usd, count) in sorted(by_category.items(), key=lambda item: -item[1][0])
    ]
    return {
        "title": "Усі авто",
        "cars_count": len(cars),
        "sold_count": len(sold),
        "operations_count": sum(c["operations_count"] for c in cars),
        "expenses": _money(exp_uah, exp_usd),
        "income": _money(inc_uah, inc_usd),
        # Прибуток рахуємо лише по проданих авто: вкладене в непродані — ще не збиток
        "profit": _money(profit_uah, profit_usd) if sold else None,
        "has_purchase": all(c["has_purchase"] for c in cars),
        "cars_without_purchase": [c["title"] for c in cars if not c["has_purchase"]],
        "categories": categories,
        "cars": [
            {key: c[key] for key in (
                "title", "mileage_km", "sold", "operations_count", "expenses", "income",
                "profit", "break_even", "has_purchase", "days_in_work",
            )}
            for c in cars
        ],
    }


# ---------- Запит до Gemini ----------


def models_to_try() -> list[str]:
    """Основна модель і запасні по черзі, без повторів."""
    primary = os.getenv("GEMINI_MODEL") or DEFAULT_MODEL
    fallbacks = os.getenv("GEMINI_FALLBACK_MODELS") or DEFAULT_FALLBACK_MODELS
    chain = [primary] + [m.strip() for m in fallbacks.split(",") if m.strip()]
    return list(dict.fromkeys(chain))


def thinking_config(model: str) -> types.ThinkingConfig | None:
    """«Роздуми» моделі оплачуються як відповідь, а цифри ми вже порахували самі.

    Виміряно 08.12.2026 на звичайному авто: gemini-3.8-flash за замовчуванням витрачала 957
    токенів роздумів (більше за саму відповідь), з LOW — 0. Lite-моделі за замовчуванням
    не «думають», а LOW навпаки вмикав роздуми (gemini-3.1-flash-lite — 1 803 токени), тож їм — нічого.
    """
    if "lite" in model:
        return None
    return types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW)


def generation_config(model: str) -> types.GenerateContentConfig:
    return types.GenerateContentConfig(
        system_instruction=prompts.SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_schema=AiResult,
        temperature=0.2,  # менше «фантазії» — аналіз має спиратися на дані
        max_output_tokens=MAX_OUTPUT_TOKENS,
        thinking_config=thinking_config(model),
    )


def _log_usage(model: str, response) -> None:
    """Скільки токенів пішло на запит, відповідь і роздуми — за даними самого Gemini."""
    usage = response.usage_metadata
    if usage is None:
        return
    logger.info(
        "Gemini %s: токени — запит %s, відповідь %s, роздуми %s",
        model, usage.prompt_token_count, usage.candidates_token_count, usage.thoughts_token_count or 0,
    )


def _validate(text: str | None, facts: dict) -> AiResult:
    """Перевірка відповіді моделі перед тим, як показати її користувачу."""
    try:
        result = AiResult.model_validate_json(text or "")
    except PydanticValidationError as error:
        raise AiBadResponseError("AI повернув відповідь у неправильному форматі. Спробуйте ще раз.") from error

    if not result.summary.strip():
        raise AiBadResponseError("AI повернув порожній висновок. Спробуйте ще раз.")

    # Категорії — лише з даних. Регістр і пробіли не важливі, назву беремо з бази
    known = {c["name"].casefold(): c["name"] for c in facts["categories"]}
    invented = [c.name for c in result.top_expense_categories if c.name.strip().casefold() not in known]
    if invented:
        logger.warning("AI назвав категорії, яких немає в даних: %s", invented)
        raise AiBadResponseError("AI назвав категорії, яких немає в даних. Спробуйте ще раз.")
    for c in result.top_expense_categories:
        c.name = known[c.name.strip().casefold()]

    # Без повторів і не більше MAX_ITEMS кожного блоку
    seen: set[str] = set()
    result.top_expense_categories = [
        c for c in result.top_expense_categories if not (c.name in seen or seen.add(c.name))
    ][:MAX_ITEMS]
    result.risks = result.risks[:MAX_ITEMS]
    result.advice = result.advice[:MAX_ITEMS]
    return result


async def _ask_gemini(prompt: str, facts: dict) -> tuple[AiResult, str]:
    """Запит до Gemini: основна модель, а якщо вона недоступна — запасні; за потреби ще один круг.

    Повертає (результат, модель, яка відповіла).
    """
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise AiUnavailableError("AI-аналіз не налаштовано: додайте GEMINI_API_KEY у файл .env і перезапустіть.")

    chain = models_to_try()
    deadline = time.monotonic() + TOTAL_TIMEOUT_S
    last: Exception | None = None
    codes: list[int] = []  # коди помилок Gemini — щоб пояснити, що саме не так
    for round_no in range(ROUNDS):
        if round_no:
            # Усі моделі «не знайдено» (404) — повтор не допоможе, справа в назвах моделей
            if codes and all(code == 404 for code in codes):
                break
            if deadline - time.monotonic() < RETRY_PAUSE_S + 5:
                break
            logger.info("Усі моделі Gemini зайняті — повторна спроба за %s с", RETRY_PAUSE_S)
            await asyncio.sleep(RETRY_PAUSE_S)
        for position, model in enumerate(chain):
            remaining = deadline - time.monotonic()
            if remaining < 5:
                break
            timeout_s = min(PRIMARY_TIMEOUT_S if position == 0 else FALLBACK_TIMEOUT_S, remaining)
            client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=int(timeout_s * 1000)))
            try:
                response = await client.aio.models.generate_content(
                    model=model, contents=prompt, config=generation_config(model)
                )
                _log_usage(model, response)
                return _validate(response.text, facts), model
            except genai_errors.APIError as error:
                logger.warning("Gemini %s відповів помилкою %s %s", model, error.code, error.status)
                if error.code in (401, 403) or (error.code == 400 and "API key" in (error.message or "")):
                    raise AiUnavailableError(
                        "Gemini не прийняв ключ. Перевірте GEMINI_API_KEY у файлі .env."
                    ) from error
                codes.append(error.code)
                last = error  # 429, 404, 5xx — пробуємо наступну модель
            except (httpx.TimeoutException, TimeoutError) as error:
                logger.warning("Gemini %s не відповів за %s с", model, round(timeout_s))
                last = error
            except AiBadResponseError as error:
                last = error  # неправильна чи обрізана відповідь — даємо шанс наступній моделі

    if isinstance(last, AiBadResponseError):
        raise last
    if codes and all(code == 404 for code in codes):
        raise AiUnavailableError(
            f"Моделі Gemini не знайдено ({', '.join(chain)}). Перевірте GEMINI_MODEL і "
            "GEMINI_FALLBACK_MODELS у файлі .env — доступні моделі покаже app.check_llm."
        )
    if isinstance(last, genai_errors.APIError) and last.code == 429:
        raise AiQuotaError(
            "Вичерпано ліміт безкоштовних запитів до Gemini. Спробуйте за хвилину "
            "(якщо вичерпано денний ліміт — завтра)."
        )
    raise AiUnavailableError(
        "Моделі Gemini зараз перевантажені й не відповіли навіть після повторної спроби. "
        "Спробуйте ще раз за кілька хвилин."
    )


# ---------- Запуск і читання аналізу ----------

# Аналізи, що виконуються зараз: повторний запуск тих самих даних заблоковано
_running: set[tuple] = set()


def _view(row: AiAnalysis, stale: bool, reused: bool = False) -> AnalysisView:
    amounts = {c["name"]: c for c in row.facts["categories"]}
    result = _stored_result(row.result)
    return AnalysisView(
        id=row.id,
        scope=row.scope,
        car_id=row.car_id,
        created_at=row.created_at,
        model=row.model,
        prompt_version=row.result.get("prompt_version"),
        stale=stale,
        reused=reused,
        summary=result.summary,
        categories=[
            CategoryView(
                name=c.name,
                comment=c.comment,
                uah=amounts.get(c.name, {}).get("uah", 0.0),
                usd=amounts.get(c.name, {}).get("usd", 0.0),
                share=amounts.get(c.name, {}).get("share", 0.0),
            )
            for c in result.top_expense_categories
        ],
        risks=result.risks,
        advice=result.advice,
        facts=Facts.model_validate(row.facts),
    )


async def _latest_row(session, car_id: int | None, owner_id: int | None) -> AiAnalysis | None:
    """Останній збережений аналіз авто (car_id) або всіх авто (бот — цього користувача)."""
    if car_id is not None:
        stmt = select(AiAnalysis).where(AiAnalysis.scope == SCOPE_CAR, AiAnalysis.car_id == car_id)
    elif owner_id is None:
        stmt = select(AiAnalysis).where(AiAnalysis.scope == SCOPE_PORTFOLIO, AiAnalysis.user_id.is_(None))
    else:
        stmt = select(AiAnalysis).where(AiAnalysis.scope == SCOPE_PORTFOLIO, AiAnalysis.user_id == owner_id)
    return await session.scalar(stmt.order_by(AiAnalysis.created_at.desc(), AiAnalysis.id.desc()).limit(1))


async def analyze(*, car_id: int | None = None, owner_id: int | None = None) -> AnalysisView:
    """Новий AI-аналіз і збереження в базі.

    car_id — одне авто; None — усі авто. owner_id — бот: лише авто цього користувача;
    None — адмінка: будь-яке авто / усі авто всіх користувачів.

    Якщо операції не змінилися з останнього аналізу, зробленого тією ж версією prompt, —
    повертаємо його (reused) без нового запиту до Gemini: той самий запит лише витратив би токени.
    """
    scope = SCOPE_CAR if car_id is not None else SCOPE_PORTFOLIO
    key = (scope, car_id, owner_id)
    if key in _running:
        raise AiBusyError("Аналіз уже виконується — зачекайте, поки він завершиться.")
    _running.add(key)
    try:
        # 1. Дані з бази. Сесію закриваємо до запиту в Gemini: він може тривати секунди
        async with db.session_factory() as session:
            facts, operations, version = await _collect(session, car_id, owner_id)
            previous = await _latest_row(session, car_id, owner_id)
            await session.commit()
        if facts["operations_count"] == 0:
            raise ValidationError("Операцій ще немає — аналізувати нічого.")

        # 2. Дані й prompt ті самі — новий запит до Gemini нічого не дасть
        if (
            previous is not None
            and previous.data_version == version
            and previous.result.get("prompt_version") == prompts.PROMPT_VERSION
        ):
            logger.info(
                "AI-аналіз %s car_id=%s: дані не змінилися — повертаємо збережений id=%s без запиту до Gemini",
                scope, car_id, previous.id,
            )
            return _view(previous, stale=False, reused=True)

        # 3. Gemini + перевірка відповіді
        prompt = prompts.build_prompt(scope, facts, operations, kyiv_today())
        result, model = await _ask_gemini(prompt, facts)

        # 4. Зберегти (з версією prompt — для кешу й щоб було видно, яким prompt зроблено аналіз)
        async with db.session_factory() as session:
            row = AiAnalysis(
                scope=scope,
                car_id=car_id,
                user_id=owner_id if scope == SCOPE_PORTFOLIO else None,
                model=model,
                facts=facts,
                result={**result.model_dump(), "prompt_version": prompts.PROMPT_VERSION},
                data_version=version,
            )
            session.add(row)
            try:
                await session.flush()
            except IntegrityError as error:  # авто видалили, поки йшов аналіз
                raise NotFoundError("Авто не знайдено — можливо, його вже видалено.") from error
            await session.refresh(row)
            await session.commit()
    finally:
        _running.discard(key)

    logger.info("AI-аналіз %s car_id=%s збережено id=%s, модель %s", scope, car_id, row.id, model)
    return _view(row, stale=False)


async def latest(*, car_id: int | None = None, owner_id: int | None = None) -> AnalysisView | None:
    """Останній збережений аналіз (без запиту до Gemini). None — аналізу ще не було."""
    async with db.session_factory() as session:
        # _collect перевіряє, що авто існує й належить owner_id, і дає відбиток даних
        _, _, version = await _collect(session, car_id, owner_id)
        row = await _latest_row(session, car_id, owner_id)
        await session.commit()
    if row is None:
        return None
    return _view(row, stale=version != row.data_version)
