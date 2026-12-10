"""Контрольовані дії AI-чату: AI пропонує → людина підтверджує → backend виконує.

AI сам не змінює фінансові дані. Його action tools (нижче) лише створюють чернетку дії
в таблиці ai_actions зі статусом pending:

    «Додай витрату 1500 грн на ремонт BMW»
    → Gemini викликає propose_expense(...) → backend перевіряє дані → чернетка #N (pending)
    → React / бот показують картку «Запропонована дія» з кнопками [Підтвердити] [Скасувати]
    → людина натискає «Підтвердити» → confirm(N) → ще раз перевірка → app/services.py
      (ті самі правила й курс НБУ, що й у формі адмінки чи в боті) → запис у Neon

Що AI може запропонувати (і тільки це):
- create_expense — нову витрату на авто;
- update_transaction — змінити категорію, суму, валюту, дату чи опис однієї наявної витрати.
Видалення, продаж авто, масові зміни й будь-який SQL — ні: таких tools немає.

Захист:
- payload — рівно ті поля, які приймає app/services.py; зайве поле → дію відхилено;
- категорія — лише одна з категорій витрат у базі; авто й операція — лише в межах розмови;
- підтвердити може лише той, хто розмовляв: адмінка — свої чернетки з сайту, користувач
  бота — лише свої;
- чернетка діє ACTION_TTL; в одній розмові — одна активна чернетка (нова замінює попередню);
- confirm блокує рядок чернетки (SELECT … FOR UPDATE): друге натискання вже бачить
  статус confirmed і нічого не записує вдруге;
- зміна операції не застосовується, якщо операцію змінили після пропозиції.

Журнал (audit log) — та сама таблиця ai_actions: хто (source, user_id) → що (action_type,
payload) → коли (created_at, decided_at) → з яким результатом (status, result, error).
Плюс рядки в логах контейнера: номер дії, тип, статус, thread_id — без тексту розмови.
"""

import json
import logging
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, db, rules, services
from app.chat_tools import CarId, ToolInputError, _car, _day, _limits
from app.errors import AppError, ConflictError, NotFoundError, ValidationError
from app.models import EXPENSE, AiAction, Car, Category, Transaction

logger = logging.getLogger(__name__)

# Скільки діє чернетка: далі підтвердити не можна — статус expired
ACTION_TTL = timedelta(minutes=30)

CREATE_EXPENSE = "create_expense"
UPDATE_TRANSACTION = "update_transaction"

PENDING, CONFIRMED, CANCELLED, FAILED, EXPIRED = "pending", "confirmed", "cancelled", "failed", "expired"

TITLES = {CREATE_EXPENSE: "Нова витрата", UPDATE_TRANSACTION: "Зміна операції"}
CURRENCY_SIGNS = {"UAH": "грн", "USD": "$"}


# ---------- Дані дії (payload): рівно те, що отримає app/services.py ----------


class ExpensePayload(BaseModel):
    """Нова витрата. extra="forbid": зайве поле в payload — дію відхилено."""

    model_config = ConfigDict(extra="forbid")

    car_id: int
    category_id: int
    operation_date: date
    amount: Decimal = Field(gt=0)
    currency: Literal["UAH", "USD"]
    description: str | None = None


class UpdatePayload(ExpensePayload):
    """Зміна витрати: які поля стануть у операції transaction_id (передаються всі)."""

    transaction_id: int


ACTION_PAYLOADS = {CREATE_EXPENSE: ExpensePayload, UPDATE_TRANSACTION: UpdatePayload}


# ---------- Що бачить людина: картка дії (React і бот) ----------


class ActionItem(BaseModel):
    label: str = Field(description="Поле: Авто, Категорія, Сума, Дата, Опис")
    value: str = Field(description="Значення після дії")
    old: str | None = Field(default=None, description="Зміна операції: значення до зміни, якщо воно інше")


class ActionView(BaseModel):
    action_id: int
    thread_id: str
    action_type: str = Field(description="create_expense або update_transaction")
    title: str = Field(description="Нова витрата / Зміна операції #N")
    status: str = Field(description="pending, confirmed, cancelled, failed або expired")
    source: str = Field(description="web — адмінка, bot — Telegram-бот")
    items: list[ActionItem]
    warning: str | None = Field(default=None, description="Попередження, наприклад можливий дубль")
    transaction_id: int | None = Field(default=None, description="Яку операцію змінюємо / яку створено")
    result: str | None = None
    error: str | None = None
    created_at: datetime
    expires_at: datetime
    decided_at: datetime | None = None


def _amount_text(amount: Decimal | str, currency: str) -> str:
    amount = Decimal(amount)
    text = f"{amount:,.0f}" if amount == amount.to_integral_value() else f"{amount:,.2f}"
    # 1 234,56 грн — пробіл між тисячами, кома перед копійками
    text = text.replace(",", " ").replace(".", ",")
    return f"{text} {CURRENCY_SIGNS.get(currency, currency)}"


def _date_text(value: str) -> str:
    return date.fromisoformat(value).strftime("%d.%m.%Y")


async def _fields(session: AsyncSession, data: dict) -> dict[str, str]:
    """Поля операції для людини: назва авто й категорії замість номерів."""
    car = await session.get(Car, data["car_id"])
    category = await session.get(Category, data["category_id"])
    fields = {
        "Авто": f"{car.brand} {car.model} {car.year}" if car else f"авто #{data['car_id']} (видалено)",
        "Категорія": category.name if category else f"#{data['category_id']}",
        "Сума": _amount_text(data["amount"], data["currency"]),
        "Дата": _date_text(data["operation_date"]),
    }
    if data.get("description"):
        fields["Опис"] = data["description"]
    return fields


async def view_action(session: AsyncSession, action: AiAction) -> ActionView:
    new = await _fields(session, action.payload)
    old = await _fields(session, action.previous) if action.previous else {}
    if old.get("Опис") and "Опис" not in new:
        new["Опис"] = "—"
    items = [
        ActionItem(label=label, value=value, old=old[label] if label in old and old[label] != value else None)
        for label, value in new.items()
    ]
    title = TITLES.get(action.action_type, action.action_type)
    if action.action_type == UPDATE_TRANSACTION:
        title += f" #{action.transaction_id}"
    return ActionView(
        action_id=action.id,
        thread_id=action.thread_id,
        action_type=action.action_type,
        title=title,
        status=action.status,
        source=action.source,
        items=items,
        warning=action.warning,
        transaction_id=action.transaction_id,
        result=action.result,
        error=action.error,
        created_at=action.created_at,
        expires_at=action.expires_at,
        decided_at=action.decided_at,
    )


def card_text(view: ActionView) -> str:
    """Картка одним текстом — для моделі й Telegram-бота."""
    lines = [view.title]
    for item in view.items:
        lines.append(f"{item.label}: {item.old} → {item.value}" if item.old else f"{item.label}: {item.value}")
    if view.warning:
        lines.append(f"⚠️ {view.warning}")
    return "\n".join(lines)


# ---------- Спільне ----------


def _json(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _source(client: str) -> str:
    """Клієнт чату («web» чи «tg:<id>») → хто в журналі: web або bot."""
    return "bot" if client.startswith("tg:") else "web"


async def _expire_old(session: AsyncSession) -> None:
    """Чернетки, яким минуло ACTION_TTL, — у статус expired (з часом рішення)."""
    await session.execute(
        update(AiAction)
        .where(AiAction.status == PENDING, AiAction.expires_at < func.now())
        .values(status=EXPIRED, decided_at=AiAction.expires_at, error="Не підтверджено вчасно.")
    )


def _snapshot(t: Transaction) -> dict:
    """Операція в тому ж вигляді, що payload, — щоб порівнювати «було» і «стане»."""
    return UpdatePayload(
        transaction_id=t.id,
        car_id=t.car_id,
        category_id=t.category_id,
        operation_date=t.operation_date,
        amount=t.amount,
        currency=t.currency,
        description=t.description,
    ).model_dump(mode="json")


def _money(value) -> Decimal:
    """Сума від моделі (число) → Decimal з копійками; ті самі правила, що й у формах."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise ToolInputError(f"Сума має бути числом, а не «{value}».") from error
    return rules.check_amount(amount).quantize(rules.CENT)


async def _expense_category(session: AsyncSession, name: str) -> Category:
    """Категорія витрат за назвою — лише з тих, що є в базі. Не знайшли — модель має перепитати."""
    categories = await crud.list_categories(session, EXPENSE)
    wanted = (name or "").strip().casefold()
    for category in categories:
        if category.name.casefold() == wanted:
            return category
    # «Купівля» → «Купівля авто»
    similar = [c for c in categories if wanted and c.name.casefold().startswith(wanted)]
    if len(similar) == 1:
        return similar[0]
    names = ", ".join(c.name for c in categories)
    raise ToolInputError(
        f"Категорії витрат «{name}» немає. Можливі: {names}. Якщо незрозуміло, яка підходить, — "
        "запитай користувача."
    )


# ---------- Підготовка чернетки ----------


async def _build_expense(
    session, config, *, amount, currency, category, car_id=None, operation_date=None, description=None
) -> dict:
    car = await _car(session, config, car_id)
    if car is None:
        raise ToolInputError(
            "Не вказано авто. Запитай користувача, до якого авто додати витрату (car_id — з list_cars)."
        )
    category_row = await _expense_category(session, category)
    payload = ExpensePayload(
        car_id=car.id,
        category_id=category_row.id,
        operation_date=rules.check_operation_date(_day(operation_date, "operation_date") or rules.kyiv_today()),
        amount=_money(amount),
        currency=rules.check_currency((currency or "").strip().upper()),
        description=rules.check_description(description),
    )
    # Можливий дубль — лише попереджаємо: дві однакові витрати бувають і насправді
    same = await session.scalar(
        select(Transaction.id)
        .where(
            Transaction.car_id == payload.car_id,
            Transaction.category_id == payload.category_id,
            Transaction.operation_date == payload.operation_date,
            Transaction.amount == payload.amount,
            Transaction.currency == payload.currency,
        )
        .limit(1)
    )
    warning = f"Схожа операція вже є: #{same} (те саме авто, категорія, дата й сума). Можливо, це дубль." if same else None
    return {
        "action_type": CREATE_EXPENSE,
        "payload": payload.model_dump(mode="json"),
        "car_id": car.id,
        "warning": warning,
    }


async def _build_update(
    session,
    config,
    *,
    transaction_id,
    category=None,
    amount=None,
    currency=None,
    operation_date=None,
    description=None,
) -> dict:
    owner_id, chat_car_id = _limits(config)
    t = await crud.get_transaction(session, transaction_id, owner_id)
    if t is None or (chat_car_id is not None and t.car_id != chat_car_id):
        raise ToolInputError(f"Операції #{transaction_id} в цій розмові немає. Номери — у find_transactions.")
    old_category = await session.get(Category, t.category_id)
    if old_category.type != EXPENSE:
        raise ToolInputError(
            "Це продаж авто — змінювати продаж AI не може. Скажи, що це робиться у формі адмінки або в боті."
        )
    previous = _snapshot(t)
    payload = UpdatePayload(
        transaction_id=t.id,
        car_id=t.car_id,
        category_id=(await _expense_category(session, category)).id if category else t.category_id,
        operation_date=rules.check_operation_date(_day(operation_date, "operation_date") or t.operation_date),
        amount=_money(amount) if amount is not None else t.amount,
        currency=rules.check_currency(currency.strip().upper()) if currency else t.currency,
        description=rules.check_description(description) if description is not None else t.description,
    ).model_dump(mode="json")
    if payload == previous:
        raise ToolInputError("Нічого не змінюється — уточни в користувача, що саме змінити.")
    return {
        "action_type": UPDATE_TRANSACTION,
        "payload": payload,
        "previous": previous,
        "car_id": t.car_id,
        "transaction_id": t.id,
    }


async def _propose(name: str, config: RunnableConfig, build, **params) -> str:
    """Перевірити дані й записати чернетку (pending). Попередня чернетка розмови — скасовується."""
    conf = config.get("configurable", {})
    thread_id = conf.get("thread_id")
    source = _source(conf.get("client", "web"))
    shown = {k: v for k, v in params.items() if v is not None and k != "description"}
    started = time.monotonic()
    try:
        async with db.session_factory() as session:
            await _expire_old(session)
            fields = await build(session, config, **params)
            replaced = await session.execute(
                update(AiAction)
                .where(AiAction.thread_id == thread_id, AiAction.status == PENDING)
                .values(status=CANCELLED, decided_at=func.now(), error="Замінено новою пропозицією.")
            )
            action = AiAction(
                thread_id=thread_id,
                source=source,
                user_id=conf.get("owner_id"),
                expires_at=datetime.now().astimezone() + ACTION_TTL,
                **fields,
            )
            session.add(action)
            await session.flush()
            await session.refresh(action)
            view = await view_action(session, action)
            await session.commit()
    except (ToolInputError, AppError) as error:
        message = error.message if isinstance(error, AppError) else str(error)
        logger.info("AI-дія tool %s %s thread=%s — не підготовлено: %s", name, shown, thread_id, message)
        return _json({"error": message})
    logger.info(
        "AI-дія #%s %s запропоновано (%s, thread=%s, user_id=%s)%s за %d мс",
        action.id, action.action_type, source, thread_id, action.user_id,
        f"; замінено попередніх: {replaced.rowcount}" if replaced.rowcount else "",
        (time.monotonic() - started) * 1000,
    )
    return _json(
        {
            "action_id": action.id,
            "status": PENDING,
            "card": card_text(view),
            "next": (
                "Нічого ще НЕ записано. Коротко перелічи дані з card і попроси користувача перевірити "
                "картку нижче й натиснути «Підтвердити» або «Скасувати». Не кажи, що операцію вже записано."
            ),
        }
    )


# ---------- Action tools (модель бачить docstring і описи параметрів) ----------

Amount = Annotated[float, "Сума, яку назвав користувач, більша за 0. Не вигадуй — немає суми, запитай."]
Currency = Annotated[str, "Валюта суми: UAH (гривні) або USD (долари). Не сказано — запитай."]
OperationDate = Annotated[str | None, "Дата операції РРРР-ММ-ДД. Не передавай — сьогодні."]


@tool
async def propose_expense(
    amount: Amount,
    currency: Currency,
    category: Annotated[
        str,
        "Категорія витрат, точно одна з: Купівля авто, Доставка, Розмитнення, Ремонт, Запчастини, Інше. "
        "Таксі, пальне, мийка, оформлення тощо — «Інше».",
    ],
    car_id: CarId = None,
    operation_date: OperationDate = None,
    description: Annotated[str | None, "Короткий опис витрати словами користувача, до 500 символів."] = None,
    *,
    config: RunnableConfig,
) -> str:
    """ЗАПРОПОНУВАТИ нову витрату на авто. Нічого не записує: створює чернетку, яку людина підтверджує
    кнопкою. Виклич, лише коли відомі авто, сума, валюта й категорія; чого не вистачає — спершу запитай."""
    return await _propose(
        "propose_expense", config, _build_expense,
        amount=amount, currency=currency, category=category, car_id=car_id,
        operation_date=operation_date, description=description,
    )


@tool
async def propose_update_transaction(
    transaction_id: Annotated[int, "Номер операції (transaction_id) з find_transactions. Не вгадуй."],
    category: Annotated[str | None, "Нова категорія витрат. Не передавай — лишити як є."] = None,
    amount: Annotated[float | None, "Нова сума. Не передавай — лишити як є."] = None,
    currency: Annotated[str | None, "Нова валюта: UAH або USD. Не передавай — лишити як є."] = None,
    operation_date: Annotated[str | None, "Нова дата РРРР-ММ-ДД. Не передавай — лишити як є."] = None,
    description: Annotated[str | None, "Новий опис. Не передавай — лишити як є."] = None,
    *,
    config: RunnableConfig,
) -> str:
    """ЗАПРОПОНУВАТИ зміну ОДНІЄЇ наявної витрати: категорії, суми, валюти, дати чи опису. Нічого не
    записує: створює чернетку, яку людина підтверджує кнопкою. Передавай лише те, що змінюється.
    Продаж авто змінювати не можна. Якщо під опис підходить кілька операцій — спершу запитай, яку саме."""
    return await _propose(
        "propose_update_transaction", config, _build_update,
        transaction_id=transaction_id, category=category, amount=amount, currency=currency,
        operation_date=operation_date, description=description,
    )


# Дії, які AI може лише запропонувати. Видалення, продажу й масових змін немає.
ACTION_TOOLS = [propose_expense, propose_update_transaction]
PROPOSE_TOOL_NAMES = {t.name for t in ACTION_TOOLS}


# ---------- Рішення людини: підтвердити / скасувати ----------


async def _locked(session: AsyncSession, action_id: int, owner_id: int | None, source: str) -> AiAction:
    """Чернетка з блокуванням рядка — і лише своя: адмінка — з сайту, користувач бота — своя."""
    action = await session.scalar(select(AiAction).where(AiAction.id == action_id).with_for_update())
    if action is None or action.source != source or (source == "bot" and action.user_id != owner_id):
        raise NotFoundError("Пропозицію не знайдено.")
    return action


def _check_pending(action: AiAction) -> None:
    if action.status == PENDING:
        return
    messages = {
        CONFIRMED: f"Цю дію вже підтверджено ({action.result}). Повторно вона не виконується.",
        CANCELLED: "Цю дію скасовано. Якщо потрібно — попросіть AI підготувати її знову.",
        EXPIRED: (
            f"Пропозиція застаріла (діє {int(ACTION_TTL.total_seconds() // 60)} хв). "
            "Попросіть AI підготувати її знову."
        ),
        FAILED: "Цю дію не вдалося виконати. Попросіть AI підготувати її знову.",
    }
    raise ConflictError(messages.get(action.status, "Цю дію вже не можна підтвердити."))


def _payload(action: AiAction):
    """Повторна перевірка payload перед виконанням: дозволений тип, рівно потрібні поля."""
    schema = ACTION_PAYLOADS.get(action.action_type)
    if schema is None:
        raise ValidationError("Таку дію AI виконувати не дозволено.")
    try:
        return schema.model_validate(action.payload)
    except PydanticValidationError as error:
        raise ValidationError("Дані дії неправильні — попросіть AI підготувати її знову.") from error


async def _execute(session: AsyncSession, action: AiAction) -> str:
    """Виконати дію звичайною бізнес-логікою (app/services.py) — як форма адмінки чи бот."""
    p = _payload(action)
    fields = {
        "car_id": p.car_id,
        "category_id": p.category_id,
        "operation_date": p.operation_date,
        "amount": p.amount,
        "currency": p.currency,
        "description": p.description,
        "type_": EXPENSE,  # AI працює лише з витратами
        "owner_id": action.user_id,  # бот — лише авто цього користувача; адмінка — None
    }
    if action.action_type == CREATE_EXPENSE:
        t = await services.create_transaction(session, **fields)
        action.transaction_id = t.id
        return f"створено операцію #{t.id}"

    t = await crud.get_transaction(session, p.transaction_id, action.user_id)
    if t is None:
        raise NotFoundError(f"Операцію #{p.transaction_id} не знайдено — можливо, її вже видалено.")
    if _snapshot(t) != action.previous:
        raise ConflictError(
            f"Операцію #{t.id} змінили після пропозиції — попросіть AI підготувати зміну заново."
        )
    await services.update_transaction(session, p.transaction_id, **fields)
    return f"змінено операцію #{t.id}"


async def confirm(action_id: int, *, owner_id: int | None = None, source: str = "web") -> ActionView:
    """Підтвердити чернетку: перевірити й виконати. Не вдалося — статус failed з поясненням."""
    async with db.session_factory() as session:
        await _expire_old(session)
        await session.commit()
        action = await _locked(session, action_id, owner_id, source)
        _check_pending(action)
        try:
            # Точка відкату: помилка дії скасовує лише її, а запис статусу failed лишається
            async with session.begin_nested():
                result = await _execute(session, action)
            action.status, action.result = CONFIRMED, result
        except AppError as error:
            action.status, action.error = FAILED, error.message
        action.decided_at = func.now()
        await session.commit()
        await session.refresh(action)
        view = await view_action(session, action)
    if view.status == CONFIRMED:
        logger.info(
            "AI-дія #%s %s підтверджено (%s, user_id=%s, thread=%s): %s",
            action_id, view.action_type, source, owner_id, view.thread_id, view.result,
        )
    else:
        logger.warning(
            "AI-дія #%s %s не виконано (%s, thread=%s): %s",
            action_id, view.action_type, source, view.thread_id, view.error,
        )
    return view


async def cancel(action_id: int, *, owner_id: int | None = None, source: str = "web") -> ActionView:
    """Скасувати чернетку: нічого не записується. Повторне скасування — без помилки."""
    async with db.session_factory() as session:
        await _expire_old(session)
        await session.commit()
        action = await _locked(session, action_id, owner_id, source)
        if action.status != CANCELLED:
            _check_pending(action)
            action.status, action.decided_at, action.result = CANCELLED, func.now(), "нічого не записано"
            await session.commit()
            await session.refresh(action)
            logger.info("AI-дія #%s %s скасовано (%s, thread=%s)", action_id, action.action_type, source, action.thread_id)
        return await view_action(session, action)


async def pending_for_thread(thread_id: str) -> ActionView | None:
    """Активна чернетка розмови — щоб показати картку разом з відповіддю чату."""
    async with db.session_factory() as session:
        action = await session.scalar(
            select(AiAction).where(
                AiAction.thread_id == thread_id, AiAction.status == PENDING, AiAction.expires_at > func.now()
            )
        )
        return await view_action(session, action) if action else None


async def recent(limit: int = 50) -> list[ActionView]:
    """Журнал дій AI — останні спершу (адмінка)."""
    async with db.session_factory() as session:
        await _expire_old(session)
        await session.commit()
        actions = await session.scalars(select(AiAction).order_by(AiAction.created_at.desc()).limit(limit))
        return [await view_action(session, action) for action in actions]
