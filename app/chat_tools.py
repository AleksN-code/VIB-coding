"""Tools AI-чату: що модель може дізнатися з бази. Лише читання.

Модель не бачить базу й не пише SQL. Вона може лише попросити backend викликати одну з функцій
нижче з простими параметрами (період, авто, кількість), а backend виконує готовий SELECT через
SQLAlchemy. Суми, кількості й частки рахує база, а не модель.

Ці tools лише читають: транзакція кожного — READ ONLY, тож навіть помилковий запис база не
виконала б. Змінити дані модель не може й через «підказку» в описі операції: дії (нова витрата,
зміна витрати) — в app/ai_actions.py, і там модель лише пропонує чернетку, а записує backend
після кнопки «Підтвердити». Видалення й масових змін немає взагалі.

Межі розмови (чиї авто, яке авто) задає backend у config розмови (app/chat.py), а не модель:
у боті — лише авто цього користувача, у чаті під авто — лише це авто.

Моделі йдуть: назва авто з роком, пробіг, суми, категорії, дати й описи операцій (до 80 символів).
VIN та імен власників у tools немає.

Кожен виклик пишеться в лог: tool, параметри, thread_id, успіх чи помилка, тривалість.
"""

import json
import logging
import time
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from sqlalchemy import case, func, select, text

from app import crud, db
from app.models import EXPENSE, INCOME, Car, Category, Transaction
from app.prompts import one_line

logger = logging.getLogger(__name__)

# Найбільше витрат, які можна отримати одним get_top_expenses
MAX_TOP_EXPENSES = 10
DEFAULT_TOP_EXPENSES = 5
# Скільки операцій з номерами повертає find_transactions
MAX_FOUND = 20
DEFAULT_FOUND = 10


class ToolInputError(Exception):
    """Неправильні параметри від моделі: повертаємо їй пояснення, щоб вона могла виправитись."""


# ---------- Спільне ----------


def _json(data: dict) -> str:
    """Компактний JSON для моделі: менше токенів, кирилиця як є."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _whole(value) -> int:
    """Суми для моделі — цілими, як в AI-аналізі."""
    return int(Decimal(value).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _money(uah, usd) -> dict:
    return {"usd": _whole(usd), "uah": _whole(uah)}


def _title(car: Car) -> str:
    return f"{car.brand} {car.model} {car.year}"


def _day(value: str | None, name: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError as error:
        raise ToolInputError(f"{name} має бути датою у форматі РРРР-ММ-ДД, а не «{value}».") from error


def _period(date_from: str | None, date_to: str | None) -> tuple[date | None, date | None]:
    start, end = _day(date_from, "date_from"), _day(date_to, "date_to")
    if start and end and start > end:
        raise ToolInputError("date_from пізніше за date_to — переплутано початок і кінець періоду.")
    return start, end


def _period_text(start: date | None, end: date | None) -> str:
    if start is None and end is None:
        return "весь час"
    return f"{start.isoformat() if start else 'від початку обліку'} … {end.isoformat() if end else 'сьогодні'}"


def _limits(config: RunnableConfig) -> tuple[int | None, int | None]:
    """Межі розмови з config: (owner_id, car_id). Їх задає backend, а не модель."""
    conf = config.get("configurable", {})
    return conf.get("owner_id"), conf.get("car_id")


async def _car(session, config: RunnableConfig, car_id: int | None) -> Car | None:
    """Авто, яким обмежити запит. None — усі авто розмови."""
    owner_id, chat_car_id = _limits(config)
    if chat_car_id is not None:
        if car_id is not None and car_id != chat_car_id:
            raise ToolInputError("У цій розмові доступне лише одне авто — даних інших авто тут немає.")
        car_id = chat_car_id
    if car_id is None:
        return None
    car = await crud.get_car(session, car_id, owner_id)
    if car is None:
        raise ToolInputError(f"Авто з car_id={car_id} немає. Номери авто — у list_cars.")
    return car


def _scoped(stmt, config: RunnableConfig, car: Car | None, start: date | None, end: date | None):
    """Лише операції авто цієї розмови й лише за період. У stmt уже є Transaction."""
    owner_id, _ = _limits(config)
    stmt = stmt.join(Car, Car.id == Transaction.car_id)
    if owner_id is not None:
        stmt = stmt.where(Car.user_id == owner_id)
    if car is not None:
        stmt = stmt.where(Car.id == car.id)
    if start is not None:
        stmt = stmt.where(Transaction.operation_date >= start)
    if end is not None:
        stmt = stmt.where(Transaction.operation_date <= end)
    return stmt


def _about(car: Car | None, start: date | None, end: date | None) -> dict:
    """Що саме пораховано — модель має назвати це у відповіді."""
    return {"period": _period_text(start, end), "cars": _title(car) if car else "усі авто розмови"}


async def _run(name: str, config: RunnableConfig, query, **params) -> str:
    """Виконати запит tool в окремій сесії «лише читання» і записати виклик у лог."""
    thread_id = config.get("configurable", {}).get("thread_id")
    shown = {key: value for key, value in params.items() if value is not None}
    started = time.monotonic()
    try:
        async with db.session_factory() as session:
            # Подвійний захист: навіть якби запит щось записував, база відмовила б
            await session.execute(text("SET TRANSACTION READ ONLY"))
            result = await query(session, config, **params)
    except ToolInputError as error:
        logger.info("AI-чат tool %s %s thread=%s — неправильні параметри: %s", name, shown, thread_id, error)
        return _json({"error": str(error)})
    except Exception as error:
        logger.warning("AI-чат tool %s %s thread=%s — помилка %s", name, shown, thread_id, type(error).__name__)
        raise
    logger.info(
        "AI-чат tool %s %s thread=%s — ok за %d мс", name, shown, thread_id, (time.monotonic() - started) * 1000
    )
    return _json(result)


# ---------- Запити до бази ----------


async def _list_cars(session, config: RunnableConfig) -> dict:
    owner_id, chat_car_id = _limits(config)
    sale_date = func.max(case((Category.type == INCOME, Transaction.operation_date)))
    stmt = (
        select(Car, func.count(Transaction.id), sale_date)
        .outerjoin(Transaction, Transaction.car_id == Car.id)
        .outerjoin(Category, Category.id == Transaction.category_id)
        .group_by(Car.id)
        .order_by(Car.id)
    )
    if owner_id is not None:
        stmt = stmt.where(Car.user_id == owner_id)
    if chat_car_id is not None:
        stmt = stmt.where(Car.id == chat_car_id)

    cars = []
    for car, count, sold_on in await session.execute(stmt):
        item = {"car_id": car.id, "title": _title(car)}
        if car.mileage is not None:
            item["mileage_km"] = car.mileage
        item["status"] = f"продано {sold_on.isoformat()}" if sold_on else "не продано"
        item["operations"] = count
        cars.append(item)
    return {"cars": cars} if cars else {"cars": [], "note": "Авто ще немає."}


async def _summary(session, config: RunnableConfig, date_from=None, date_to=None, car_id=None) -> dict:
    start, end = _period(date_from, date_to)
    car = await _car(session, config, car_id)
    stmt = _scoped(
        select(
            Car.id,
            Car.brand,
            Car.model,
            Car.year,
            Category.type,
            func.sum(Transaction.amount_uah),
            func.sum(Transaction.amount_usd),
            func.count(Transaction.id),
        )
        .select_from(Transaction)
        .join(Category, Category.id == Transaction.category_id),
        config,
        car,
        start,
        end,
    ).group_by(Car.id, Category.type).order_by(Car.id)

    zero = lambda: [Decimal(0), Decimal(0), 0]  # noqa: E731 — грн, $, кількість
    totals = {EXPENSE: zero(), INCOME: zero()}
    by_car: dict[int, dict] = {}
    for id_, brand, model, year, type_, uah, usd, count in await session.execute(stmt):
        per_car = by_car.setdefault(id_, {"title": f"{brand} {model} {year}", EXPENSE: zero(), INCOME: zero()})
        for target in (totals[type_], per_car[type_]):
            target[0] += uah
            target[1] += usd
            target[2] += count

    # Чи продано авто взагалі (за весь час, а не лише в цьому періоді): від цього залежить,
    # що означає від'ємне income_minus_expenses — збиток після продажу чи гроші, вкладені в непродане
    sold_ids = set(
        await session.scalars(
            select(Transaction.car_id)
            .join(Category, Category.id == Transaction.category_id)
            .where(Category.type == INCOME, Transaction.car_id.in_(list(by_car) or [0]))
            .distinct()
        )
    )

    expenses, income = totals[EXPENSE], totals[INCOME]
    result = {
        **_about(car, start, end),
        "operations": expenses[2] + income[2],
        "expenses": {**_money(expenses[0], expenses[1]), "count": expenses[2]},
        "income": {**_money(income[0], income[1]), "count": income[2]},
        "income_minus_expenses": _money(income[0] - expenses[0], income[1] - expenses[1]),
    }
    if car is not None:
        result["sold"] = car.id in sold_ids
    elif len(by_car) > 1:
        result["by_car"] = [
            {
                "car_id": id_,
                "title": c["title"],
                "sold": id_ in sold_ids,
                "expenses": _money(*c[EXPENSE][:2]),
                "income": _money(*c[INCOME][:2]),
                "income_minus_expenses": _money(c[INCOME][0] - c[EXPENSE][0], c[INCOME][1] - c[EXPENSE][1]),
            }
            for id_, c in by_car.items()
        ]
    if result["operations"] == 0:
        result["note"] = "За цей період операцій немає."
    return result


async def _categories(session, config: RunnableConfig, date_from=None, date_to=None, car_id=None) -> dict:
    start, end = _period(date_from, date_to)
    car = await _car(session, config, car_id)
    total_uah = func.sum(Transaction.amount_uah)
    stmt = _scoped(
        select(Category.name, total_uah, func.sum(Transaction.amount_usd), func.count(Transaction.id))
        .select_from(Transaction)
        .join(Category, Category.id == Transaction.category_id)
        .where(Category.type == EXPENSE),
        config,
        car,
        start,
        end,
    ).group_by(Category.name).order_by(total_uah.desc())
    rows = (await session.execute(stmt)).all()

    all_uah = sum((row[1] for row in rows), Decimal(0))
    all_usd = sum((row[2] for row in rows), Decimal(0))
    result = {
        **_about(car, start, end),
        "expenses_total": _money(all_uah, all_usd),
        # Частка — від усіх витрат за період, у %, як в AI-аналізі (за сумами в грн)
        "categories": [
            {
                "category": name,
                **_money(uah, usd),
                "share_pct": float(round(uah / all_uah * 100, 1)) if all_uah else 0.0,
                "count": count,
            }
            for name, uah, usd, count in rows
        ],
    }
    if not rows:
        result["note"] = "За цей період витрат немає."
    return result


async def _top_expenses(
    session, config: RunnableConfig, date_from=None, date_to=None, limit=DEFAULT_TOP_EXPENSES, car_id=None
) -> dict:
    start, end = _period(date_from, date_to)
    car = await _car(session, config, car_id)
    limit = max(1, min(limit or DEFAULT_TOP_EXPENSES, MAX_TOP_EXPENSES))

    def expenses(columns):
        base = select(*columns).select_from(Transaction).join(Category, Category.id == Transaction.category_id)
        return _scoped(base.where(Category.type == EXPENSE), config, car, start, end)

    rows = (
        await session.execute(
            expenses([Transaction, Category.name, Car])
            .order_by(Transaction.amount_uah.desc(), Transaction.operation_date.desc())
            .limit(limit)
        )
    ).all()
    total = await session.scalar(expenses([func.count(Transaction.id)]))

    items = []
    for t, category, c in rows:
        item = {"date": t.operation_date.isoformat()}
        if car is None:
            item["car"] = _title(c)
        item.update(category=category, **_money(t.amount_uah, t.amount_usd))
        if t.description:
            item["description"] = one_line(t.description)
        items.append(item)
    result = {**_about(car, start, end), "shown": f"{len(items)} з {total}", "expenses": items}
    if not items:
        result["note"] = "За цей період витрат немає."
    return result


async def _find_transactions(
    session,
    config: RunnableConfig,
    date_from=None,
    date_to=None,
    category=None,
    limit=DEFAULT_FOUND,
    car_id=None,
    text=None,
) -> dict:
    start, end = _period(date_from, date_to)
    car = await _car(session, config, car_id)
    limit = max(1, min(limit or DEFAULT_FOUND, MAX_FOUND))

    def operations(columns):
        stmt = _scoped(
            select(*columns).select_from(Transaction).join(Category, Category.id == Transaction.category_id),
            config, car, start, end,
        )
        if category:
            stmt = stmt.where(func.lower(Category.name).startswith(category.strip().lower()))
        if text and text.strip():
            # Слово з опису — як текст, а не як шаблон: %, _ і \ в ньому нічого не означають
            stmt = stmt.where(Transaction.description.icontains(text.strip(), autoescape=True))
        return stmt

    rows = (
        await session.execute(
            operations([Transaction, Category, Car])
            .order_by(Transaction.operation_date.desc(), Transaction.id.desc())
            .limit(limit)
        )
    ).all()
    total = await session.scalar(operations([func.count(Transaction.id)]))

    items = []
    for t, cat, c in rows:
        item = {"transaction_id": t.id, "date": t.operation_date.isoformat()}
        if car is None:
            item["car"] = _title(c)
        # Сума так, як її ввели (amount + currency), — саме її змінює propose_update_transaction
        item.update(type="продаж" if cat.type == INCOME else "витрата", category=cat.name,
                    amount=float(t.amount), currency=t.currency)
        if t.description:
            item["description"] = one_line(t.description)
        items.append(item)
    result = {**_about(car, start, end), "shown": f"{len(items)} з {total}", "operations": items}
    if not items:
        result["note"] = "Таких операцій немає."
    return result


# ---------- Tools: опис для моделі + виклик запиту ----------
#
# Docstring і описи параметрів (Annotated) — це те, що модель бачить про tool:
# з них вона вирішує, який tool викликати й з якими параметрами.
# config (RunnableConfig) модель не бачить — його передає LangGraph: thread_id і межі розмови.

DateFrom = Annotated[str | None, "Початок періоду, РРРР-ММ-ДД, включно. Не передавай — від початку обліку."]
DateTo = Annotated[str | None, "Кінець періоду, РРРР-ММ-ДД, включно. Не передавай — по сьогодні."]
CarId = Annotated[int | None, "car_id з list_cars — лише одне авто. Не передавай — усі авто розмови."]
Limit = Annotated[int, f"Скільки найбільших витрат показати: від 1 до {MAX_TOP_EXPENSES}."]


@tool
async def list_cars(config: RunnableConfig) -> str:
    """Авто цієї розмови: car_id, назва з роком, пробіг, статус (продано чи ні) і кількість операцій.
    Виклич, щоб дізнатися car_id авто за назвою або які авто є."""
    return await _run("list_cars", config, _list_cars)


@tool
async def get_transactions_summary(
    date_from: DateFrom = None, date_to: DateTo = None, car_id: CarId = None, *, config: RunnableConfig
) -> str:
    """Підсумок за період: витрати, дохід (продаж авто), income_minus_expenses (дохід − витрати
    за період), кількість операцій і чи продано авто (sold); для кількох авто — ще й по кожному (by_car).
    Для проданого авто за весь час income_minus_expenses — його прибуток (від'ємне — збиток).
    Для непроданого авто від'ємне значення — це вкладені гроші, а не збиток."""
    return await _run(
        "get_transactions_summary", config, _summary, date_from=date_from, date_to=date_to, car_id=car_id
    )


@tool
async def get_category_totals(
    date_from: DateFrom = None, date_to: DateTo = None, car_id: CarId = None, *, config: RunnableConfig
) -> str:
    """Витрати за категоріями за період: сума, частка від усіх витрат (share_pct, %) і кількість операцій,
    найбільші спершу."""
    return await _run("get_category_totals", config, _categories, date_from=date_from, date_to=date_to, car_id=car_id)


@tool
async def get_top_expenses(
    date_from: DateFrom = None,
    date_to: DateTo = None,
    limit: Limit = DEFAULT_TOP_EXPENSES,
    car_id: CarId = None,
    *,
    config: RunnableConfig,
) -> str:
    """Найбільші окремі витрати за період: дата, авто, категорія, сума й опис; shown — скільки показано з усіх."""
    return await _run(
        "get_top_expenses", config, _top_expenses, date_from=date_from, date_to=date_to, limit=limit, car_id=car_id
    )


@tool
async def find_transactions(
    date_from: DateFrom = None,
    date_to: DateTo = None,
    category: Annotated[str | None, "Лише ця категорія (назва або її початок). Не передавай — усі."] = None,
    limit: Annotated[int, f"Скільки операцій показати: від 1 до {MAX_FOUND}."] = DEFAULT_FOUND,
    car_id: CarId = None,
    text: Annotated[str | None, "Лише операції, в описі яких є це слово (наприклад «мийк»). Не передавай — усі."] = None,
    *,
    config: RunnableConfig,
) -> str:
    """Операції з номерами (transaction_id), нові спершу: дата, авто, тип, категорія, сума й валюта, як їх
    ввели, опис. Виклич, щоб знайти номер операції, яку користувач хоче змінити чи видалити."""
    return await _run(
        "find_transactions", config, _find_transactions,
        date_from=date_from, date_to=date_to, category=category, limit=limit, car_id=car_id, text=text,
    )


# Tools, які лише читають. Дії (запропонувати витрату чи зміну) — в app/ai_actions.py:
# вони теж нічого не записують в операції, а лише створюють чернетку для підтвердження людиною.
TOOLS = [list_cars, get_transactions_summary, get_category_totals, get_top_expenses, find_transactions]
