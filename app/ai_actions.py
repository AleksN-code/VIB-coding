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
- update_transaction — змінити категорію, суму, валюту, дату чи опис однієї наявної витрати;
- delete_transaction — видалити одну витрату (міграція 0007). Повні дані видаленої операції
  лишаються в журналі (previous).
Видалення продажу чи авто, масові зміни й будь-який SQL — ні: таких tools немає.
Витрата на кілька авто («по 3000 грн на кожне») — це кілька окремих чернеток, по одній на авто
(не більше MAX_PROPOSALS_PER_TURN за відповідь): кожну людина бачить, кожна окремо в журналі.
«Підтвердити всі» в боті й на сайті — лише натискає «Підтвердити» по черзі на кожній; видалення
туди не входять — кожне людина підтверджує окремо.

Захист:
- payload — рівно ті поля, які приймає app/services.py; зайве поле → дію відхилено;
- категорія — лише одна з категорій витрат у базі; авто й операція — лише в межах розмови;
- підтвердити може лише той, хто розмовляв: на сайті — свої чернетки з сайту (адміністратор —
  свої, користувач — свої), у боті — свої з бота;
- чернетка діє ACTION_TTL; нова відповідь з пропозиціями скасовує чернетки попередніх відповідей;
- сума й валюта — лише ті, що назвала людина (або частка названої суми), — модель не вгадує;
- confirm блокує рядок чернетки (SELECT … FOR UPDATE): друге натискання вже бачить
  статус confirmed і нічого не записує вдруге;
- зміна операції не застосовується, якщо операцію змінили після пропозиції.

Журнал (audit log) — та сама таблиця ai_actions: хто (source, user_id) → що (action_type,
payload) → коли (created_at, decided_at) → з яким результатом (status, result, error).
Плюс рядки в логах контейнера: номер дії, тип, статус, thread_id — без тексту розмови.
"""

import json
import logging
import re
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState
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
# Скільки дій AI може запропонувати в одній відповіді (наприклад, по витраті на кожне авто)
MAX_PROPOSALS_PER_TURN = 10

CREATE_EXPENSE = "create_expense"
UPDATE_TRANSACTION = "update_transaction"
DELETE_TRANSACTION = "delete_transaction"

PENDING, CONFIRMED, CANCELLED, FAILED, EXPIRED = "pending", "confirmed", "cancelled", "failed", "expired"

TITLES = {CREATE_EXPENSE: "Нова витрата", UPDATE_TRANSACTION: "Зміна операції", DELETE_TRANSACTION: "Видалення операції"}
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


class DeletePayload(BaseModel):
    """Видалення витрати: лише номер операції. Як вона виглядала — у previous (для картки й журналу)."""

    model_config = ConfigDict(extra="forbid")

    transaction_id: int


ACTION_PAYLOADS = {CREATE_EXPENSE: ExpensePayload, UPDATE_TRANSACTION: UpdatePayload, DELETE_TRANSACTION: DeletePayload}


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
    payload: dict = Field(
        description="Дані дії як є (car_id, category_id, operation_date, amount, currency, description) — "
        "для форми «Змінити»"
    )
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
    if action.action_type == DELETE_TRANSACTION:
        # Видалення: показуємо операцію, яку буде видалено (як вона була на момент пропозиції)
        items = [ActionItem(label=label, value=value) for label, value in (await _fields(session, action.previous)).items()]
    else:
        new = await _fields(session, action.payload)
        old = await _fields(session, action.previous) if action.previous else {}
        if old.get("Опис") and "Опис" not in new:
            new["Опис"] = "—"
        items = [
            ActionItem(label=label, value=value, old=old[label] if label in old and old[label] != value else None)
            for label, value in new.items()
        ]
    title = TITLES.get(action.action_type, action.action_type)
    if action.action_type in (UPDATE_TRANSACTION, DELETE_TRANSACTION):
        title += f" #{action.transaction_id}"
    return ActionView(
        action_id=action.id,
        thread_id=action.thread_id,
        action_type=action.action_type,
        title=title,
        status=action.status,
        source=action.source,
        items=items,
        payload=action.payload,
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


# ---------- Чи назвав це користувач сам (а не модель вгадала) ----------
#
# Інструкція просить модель перепитати суму й валюту, але модель інколи «підставляє» їх сама.
# Тому backend перевіряє: сума й валюта мають бути в останніх повідомленнях людини.

# Скільки останніх повідомлень людини дивимось: питання + відповіді на уточнення
SAID_MESSAGES = 3
CURRENCY_WORDS = {
    "UAH": re.compile(r"грн|грив|₴|\buah\b|\bгр\b", re.IGNORECASE),
    "USD": re.compile(r"\$|дол|\busd\b|бакс|\bу\.?\s?о\b", re.IGNORECASE),
}
# Числа в тексті: «1500», «1 500», «99,50», «2к», «1.5 тис»
NUMBER_RE = re.compile(r"(\d+(?:[ \u00a0\u202f]\d{3})*(?:[.,]\d+)?)\s*(тис|к\b|k\b)?", re.IGNORECASE)


def user_words(state: dict) -> str:
    """Останні повідомлення людини в розмові — без службових приміток про рішення."""
    texts = [m.text for m in state.get("messages", []) if isinstance(m, HumanMessage)][-SAID_MESSAGES:]
    lines = [line for text in texts for line in text.splitlines() if not line.startswith("[Службова примітка")]
    return "\n".join(lines)


def _numbers(text: str) -> set[Decimal]:
    found = set()
    for number, thousands in NUMBER_RE.findall(text):
        value = Decimal(re.sub(r"[ \u00a0\u202f]", "", number).replace(",", "."))
        found.add(value)
        if thousands:
            found.add(value * 1000)
    return found


def _check_said(said: str, amount: Decimal | None = None, currency: str | None = None) -> None:
    """Сума й валюта — лише ті, що назвала людина. Ні — модель має перепитати, а не вгадувати.

    Сума може бути й часткою названої: «3000 грн порівну на 3 авто» → по 1000 (до MAX_PROPOSALS_PER_TURN частин).
    """
    if amount is not None:
        named = _numbers(said)
        if not any(
            abs(amount * parts - number) <= rules.CENT * parts
            for number in named
            for parts in range(1, MAX_PROPOSALS_PER_TURN + 1)
        ):
            raise ToolInputError(
                f"Користувач не називав суму {amount}. Не вгадуй: запитай, яка сума, і чекай відповіді."
            )
    if currency is not None:
        named = {code for code, words in CURRENCY_WORDS.items() if words.search(said)}
        if currency not in named:
            raise ToolInputError(
                "Користувач не назвав валюту. Не вгадуй: запитай «у гривнях чи доларах?» і чекай відповіді."
                if not named
                else f"Користувач назвав валюту {', '.join(sorted(named))}, а не {currency}."
            )


# ---------- Підготовка чернетки ----------


async def _build_expense(
    session, config, *, said, amount, currency, category, car_id=None, operation_date=None, description=None
) -> dict:
    car = await _car(session, config, car_id)
    if car is None:
        raise ToolInputError(
            "Не вказано авто. Запитай користувача, до якого авто додати витрату (car_id — з list_cars)."
        )
    amount = _money(amount)
    currency = rules.check_currency((currency or "").strip().upper())
    _check_said(said, amount, currency)
    category_row = await _expense_category(session, category)
    payload = ExpensePayload(
        car_id=car.id,
        category_id=category_row.id,
        operation_date=rules.check_operation_date(_day(operation_date, "operation_date") or rules.kyiv_today()),
        amount=amount,
        currency=currency,
        description=rules.check_description(description),
    )
    return {
        "action_type": CREATE_EXPENSE,
        "payload": payload.model_dump(mode="json"),
        "car_id": car.id,
        "warning": await _expense_warning(session, payload),
    }


async def _expense_warning(session: AsyncSession, payload: ExpensePayload) -> str | None:
    """Попередження на картці нової витрати — лише попереджаємо, не блокуємо:
    авто вже продано (витрата зменшить його прибуток) і можливий дубль."""
    warnings = []
    if await crud.car_is_sold(session, payload.car_id):
        warnings.append("Авто вже продано — ця витрата зменшить його прибуток.")
    duplicate = await _duplicate_warning(session, payload)
    if duplicate:
        warnings.append(duplicate)
    return " ".join(warnings) or None


async def _duplicate_warning(session: AsyncSession, payload: ExpensePayload) -> str | None:
    """Можливий дубль: дві однакові витрати бувають і насправді."""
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
    if same is None:
        return None
    return f"Схожа операція вже є: #{same} (те саме авто, категорія, дата й сума). Можливо, це дубль."


async def _build_update(
    session,
    config,
    *,
    said,
    transaction_id,
    category=None,
    amount=None,
    currency=None,
    operation_date=None,
    description=None,
) -> dict:
    amount = _money(amount) if amount is not None else None
    currency = rules.check_currency(currency.strip().upper()) if currency else None
    _check_said(said, amount, currency)
    t = await _own_expense(session, config, transaction_id, "змінювати")
    previous = _snapshot(t)
    payload = UpdatePayload(
        transaction_id=t.id,
        car_id=t.car_id,
        category_id=(await _expense_category(session, category)).id if category else t.category_id,
        operation_date=rules.check_operation_date(_day(operation_date, "operation_date") or t.operation_date),
        amount=amount if amount is not None else t.amount,
        currency=currency or t.currency,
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


async def _own_expense(session, config, transaction_id: int, verb: str) -> Transaction:
    """Витрата в межах розмови (бот — лише свої, чат авто — лише цього авто). Продаж — ні."""
    owner_id, chat_car_id = _limits(config)
    t = await crud.get_transaction(session, transaction_id, owner_id)
    if t is None or (chat_car_id is not None and t.car_id != chat_car_id):
        raise ToolInputError(f"Операції #{transaction_id} в цій розмові немає. Номери — у find_transactions.")
    category = await session.get(Category, t.category_id)
    if category.type != EXPENSE:
        raise ToolInputError(
            f"Це продаж авто — {verb} продаж AI не може. Скажи, що це робиться у формі адмінки або в боті."
        )
    return t


async def _build_delete(session, config, *, transaction_id) -> dict:
    t = await _own_expense(session, config, transaction_id, "видаляти")
    return {
        "action_type": DELETE_TRANSACTION,
        "payload": DeletePayload(transaction_id=t.id).model_dump(mode="json"),
        # Повні дані операції: що саме видаляємо (картка) і що видалено (журнал)
        "previous": _snapshot(t),
        "car_id": t.car_id,
        "transaction_id": t.id,
    }


async def _propose(name: str, config: RunnableConfig, build, **params) -> str:
    """Перевірити дані й записати чернетку (pending).

    Чернетки попередніх відповідей скасовує app/chat.py після відповіді (replace_older): в одній
    відповіді AI може запропонувати кілька дій — по одній на авто, — і вони не скасовують одна одну.
    """
    conf = config.get("configurable", {})
    thread_id = conf.get("thread_id")
    source = _source(conf.get("client", "web"))
    shown = {k: v for k, v in params.items() if v is not None and k not in ("description", "said")}
    started = time.monotonic()
    try:
        async with db.session_factory() as session:
            await _expire_old(session)
            fields = await build(session, config, **params)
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
        "AI-дія #%s %s запропоновано (%s, thread=%s, user_id=%s) за %d мс",
        action.id, action.action_type, source, thread_id, action.user_id, (time.monotonic() - started) * 1000,
    )
    return _json(
        {
            "action_id": action.id,
            "status": PENDING,
            "card": card_text(view),
            "next": (
                "Нічого ще НЕ виконано. Коротко скажи, що підготовлено, і попроси користувача перевірити "
                "картку нижче й натиснути кнопку на ній. Не кажи, що операцію вже записано, змінено чи видалено."
            ),
        }
    )


# ---------- Action tools (модель бачить docstring і описи параметрів) ----------

Amount = Annotated[float, "Сума, яку назвав користувач, більша за 0. Не вигадуй — немає суми, запитай."]
Currency = Annotated[str, "Валюта суми: UAH (гривні) або USD (долари). Не сказано — запитай."]
OperationDate = Annotated[str | None, "Дата операції РРРР-ММ-ДД. Не передавай — сьогодні."]
PROPOSE_NAMES = ("propose_expense", "propose_update_transaction", "propose_delete_transaction")
TOO_MANY = (
    f"Забагато пропозицій за раз — не більше {MAX_PROPOSALS_PER_TURN} в одній відповіді. "
    "Нічого не створено: скажи користувачу й запропонуй розбити на частини."
)
# Витрата на кілька авто: людина має сказати, як розподілити суму («кожному», «порівну», «по 200»)
SPLIT_RE = re.compile(r"кожн|порівну|поровну|поділ|розділ|розподіл|\bпо\s*\d", re.IGNORECASE)
ASK_SPLIT = (
    "Користувач не сказав, як розподілити суму між авто. Нічого не створено: запитай — "
    "«кожному авто по N чи N порівну на всі?» — і чекай відповіді."
)


def _turn_proposals(state: dict) -> int:
    """Скільки дій модель пропонує в цій відповіді (після останнього питання людини), разом з поточною."""
    count = 0
    for message in reversed(state.get("messages", [])):
        if isinstance(message, HumanMessage):
            break
        if isinstance(message, AIMessage):
            count += sum(1 for call in message.tool_calls if call["name"] in PROPOSE_NAMES)
    return count


def _turn_expense_amounts(state: dict) -> list:
    """Суми всіх propose_expense цієї відповіді (разом з поточним викликом)."""
    amounts = []
    for message in reversed(state.get("messages", [])):
        if isinstance(message, HumanMessage):
            break
        if isinstance(message, AIMessage):
            amounts += [call["args"].get("amount") for call in message.tool_calls if call["name"] == "propose_expense"]
    return amounts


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
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """ЗАПРОПОНУВАТИ нову витрату на ОДНЕ авто. Нічого не записує: створює чернетку, яку людина підтверджує
    кнопкою. Виклич, лише коли відомі авто, сума, валюта й категорія; чого не вистачає — спершу запитай.
    Витрата на кілька авто — виклич окремо для кожного авто (car_id з list_cars)."""
    proposals = _turn_proposals(state)
    if proposals > MAX_PROPOSALS_PER_TURN:
        return _json({"error": TOO_MANY})
    # Однакова сума на кілька авто — а людина не сказала «кожному» чи «порівну»: перепитати
    if len(_turn_expense_amounts(state)) > 1 and len(set(_turn_expense_amounts(state))) == 1:
        if not SPLIT_RE.search(user_words(state)):
            return _json({"error": ASK_SPLIT})
    return await _propose(
        "propose_expense", config, _build_expense, said=user_words(state),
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
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """ЗАПРОПОНУВАТИ зміну ОДНІЄЇ наявної витрати: категорії, суми, валюти, дати чи опису. Нічого не
    записує: створює чернетку, яку людина підтверджує кнопкою. Передавай лише те, що змінюється.
    Продаж авто змінювати не можна. Якщо під опис підходить кілька операцій — спершу запитай, яку саме."""
    if _turn_proposals(state) > MAX_PROPOSALS_PER_TURN:
        return _json({"error": TOO_MANY})
    return await _propose(
        "propose_update_transaction", config, _build_update, said=user_words(state),
        transaction_id=transaction_id, category=category, amount=amount, currency=currency,
        operation_date=operation_date, description=description,
    )


@tool
async def propose_delete_transaction(
    transaction_id: Annotated[int, "Номер витрати (transaction_id) з find_transactions. Не вгадуй."],
    *,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """ЗАПРОПОНУВАТИ видалити ОДНУ витрату. Нічого не видаляє: створює чернетку, яку людина підтверджує
    кнопкою «Видалити». Кілька витрат — окремий виклик на кожну (номери з find_transactions).
    Продаж і авто видаляти не можна. Не впевнений, яку саме операцію мають на увазі, — спершу запитай."""
    if _turn_proposals(state) > MAX_PROPOSALS_PER_TURN:
        return _json({"error": TOO_MANY})
    return await _propose("propose_delete_transaction", config, _build_delete, transaction_id=transaction_id)


# Дії, які AI може лише запропонувати. Видалення продажу чи авто й масових змін немає: кілька
# операцій — це кілька окремих чернеток, кожну людина бачить і підтверджує, кожна окремо в журналі.
ACTION_TOOLS = [propose_expense, propose_update_transaction, propose_delete_transaction]
PROPOSE_TOOL_NAMES = {t.name for t in ACTION_TOOLS}
assert PROPOSE_TOOL_NAMES == set(PROPOSE_NAMES)


# ---------- Рішення людини: підтвердити / скасувати ----------


async def _locked(session: AsyncSession, action_id: int, owner_id: int | None, source: str) -> AiAction:
    """Чернетка з блокуванням рядка — і лише своя: з того самого інтерфейсу (сайт чи бот) і того самого
    користувача (owner_id; у адміністратора сайту — None, як у його чернеток)."""
    action = await session.scalar(select(AiAction).where(AiAction.id == action_id).with_for_update())
    if action is None or action.source != source or action.user_id != owner_id:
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
    if action.action_type == DELETE_TRANSACTION:
        t = await crud.get_transaction(session, p.transaction_id, action.user_id)
        if t is None:
            raise NotFoundError(f"Операцію #{p.transaction_id} не знайдено — можливо, її вже видалено.")
        # Видаляємо рівно ту операцію, яку людина бачила на картці
        if _snapshot(t) != action.previous:
            raise ConflictError(f"Операцію #{t.id} змінили після пропозиції — нічого не видалено.")
        await services.delete_transaction(session, t.id, owner_id=action.user_id)
        return f"видалено операцію #{t.id}"

    fields = {
        "car_id": p.car_id,
        "category_id": p.category_id,
        "operation_date": p.operation_date,
        "amount": p.amount,
        "currency": p.currency,
        "description": p.description,
        "type_": EXPENSE,  # AI працює лише з витратами
        "owner_id": action.user_id,  # користувач (бот чи сайт) — лише свої авто; адміністратор сайту — None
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


async def edit(
    action_id: int,
    *,
    category_id: int,
    operation_date: date,
    amount: Decimal,
    currency: str,
    description: str | None,
    owner_id: int | None = None,
    source: str = "web",
) -> ActionView:
    """Людина виправила чернетку у формі «Змінити». Нічого не записується в операції: backend
    перевіряє дані тими самими правилами й створює нову чернетку замість цієї (у журналі видно обидві)."""
    async with db.session_factory() as session:
        await _expire_old(session)
        await session.commit()
        old = await _locked(session, action_id, owner_id, source)
        _check_pending(old)
        category = await crud.get_category(session, category_id)
        if category is None or category.type != EXPENSE:
            raise ValidationError("Оберіть категорію витрат.")
        if old.action_type == DELETE_TRANSACTION:
            raise ValidationError("Видалення не змінюють — скасуйте картку, якщо видаляти не потрібно.")
        schema = ACTION_PAYLOADS[old.action_type]
        payload = schema(
            **{
                **old.payload,
                "category_id": category.id,
                "operation_date": rules.check_operation_date(operation_date),
                "amount": rules.check_amount(amount).quantize(rules.CENT),
                "currency": rules.check_currency(currency),
                "description": rules.check_description(description),
            }
        )
        data = payload.model_dump(mode="json")
        if data == old.payload:
            raise ValidationError("Нічого не змінено.")
        if old.previous is not None and data == {**old.previous}:
            raise ValidationError("Нічого не змінюється порівняно з операцією.")
        new = AiAction(
            thread_id=old.thread_id,
            action_type=old.action_type,
            payload=data,
            previous=old.previous,
            source=old.source,
            user_id=old.user_id,
            car_id=old.car_id,
            transaction_id=old.transaction_id,
            warning=await _expense_warning(session, payload) if old.action_type == CREATE_EXPENSE else None,
            expires_at=datetime.now().astimezone() + ACTION_TTL,
        )
        session.add(new)
        await session.flush()
        old.status, old.decided_at = CANCELLED, func.now()
        old.result = f"змінено вручну → дія #{new.id}"
        await session.commit()
        await session.refresh(new)
        view = await view_action(session, new)
    logger.info(
        "AI-дія #%s %s змінено вручну → нова чернетка #%s (%s, thread=%s)",
        action_id, view.action_type, view.action_id, source, view.thread_id,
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


async def replace_older(thread_id: str, keep_ids: list[int]) -> int:
    """AI запропонував нові дії — чернетки попередніх відповідей цієї розмови скасовуються.
    Повертає, скільки скасовано."""
    async with db.session_factory() as session:
        result = await session.execute(
            update(AiAction)
            .where(AiAction.thread_id == thread_id, AiAction.status == PENDING, AiAction.id.not_in(keep_ids))
            .values(status=CANCELLED, decided_at=func.now(), result="замінено новою пропозицією")
        )
        await session.commit()
    if result.rowcount:
        logger.info("AI-чат thread=%s: попередні чернетки скасовано (%s) — є нові пропозиції", thread_id, result.rowcount)
    return result.rowcount


async def pending_views(action_ids: list[int]) -> list[ActionView]:
    """Чернетки, які AI щойно запропонував, — щоб показати картки разом з відповіддю чату."""
    async with db.session_factory() as session:
        actions = await session.scalars(
            select(AiAction)
            .where(AiAction.id.in_(action_ids), AiAction.status == PENDING, AiAction.expires_at > func.now())
            .order_by(AiAction.id)
        )
        return [await view_action(session, action) for action in actions]


async def recent(limit: int = 50, owner_id: int | None = None) -> list[ActionView]:
    """Журнал дій AI — останні спершу. owner_id — лише дії цього користувача (з сайту й бота);
    None — усі (адміністратор)."""
    stmt = select(AiAction).order_by(AiAction.created_at.desc()).limit(limit)
    if owner_id is not None:
        stmt = stmt.where(AiAction.user_id == owner_id)
    async with db.session_factory() as session:
        await _expire_old(session)
        await session.commit()
        actions = await session.scalars(stmt)
        return [await view_action(session, action) for action in actions]
