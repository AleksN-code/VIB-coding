"""Дії з авто й операціями — спільні для Telegram-бота і web-адмінки.

Будь-яка зміна проходить однаковий шлях, звідки б вона не прийшла:

    перевірка даних (app/rules.py)
    → правила обліку (продаж лише один, тип операції не змінюється)
    → курс НБУ на дату операції
    → запис через SQLAlchemy (app/crud.py) у Neon

Помилки — з app/errors.py, з текстом для людини.

owner_id: бот передає id користувача — він може змінювати лише свої авто й операції;
web-адмінка передає None — вона бачить усі авто.

commit робить той, хто викликає (бот або API): так дія й відповідь користувачу
бачать ту саму транзакцію бази.
"""

import asyncio
import logging
from datetime import date
from decimal import Decimal

from sqlalchemy import delete, func, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, nbu, photos, rules
from app.errors import ConflictError, NotFoundError, RateUnavailableError, ValidationError
from app.models import EXPENSE, INCOME, Car, CarPhoto, Category, Transaction, User

logger = logging.getLogger(__name__)

ALREADY_SOLD = "Це авто вже продано — другий продаж не записано."


# ---------- Допоміжні ----------


async def usd_rate_on(day: date) -> Decimal:
    """Курс НБУ на дату. Запит до сайту НБУ — в окремому потоці, щоб не зупиняти бота й API."""
    try:
        return await asyncio.to_thread(nbu.get_usd_rate, day)
    except nbu.NbuRateError as error:
        logger.warning("Курс НБУ недоступний: %s", error)
        raise RateUnavailableError(
            "Не вдалося отримати офіційний курс долара НБУ, тому операцію не збережено. "
            "Спробуйте ще раз за хвилину."
        ) from error


async def _car(session: AsyncSession, car_id: int, owner_id: int | None, lock: bool = False) -> Car:
    car = await crud.get_car(session, car_id, owner_id, lock=lock)
    if car is None:
        raise NotFoundError("Авто не знайдено.")
    return car


async def _user(session: AsyncSession, user_id: int) -> User:
    user = await session.get(User, user_id)
    if user is None:
        raise NotFoundError("Власника не знайдено — оберіть користувача зі списку.")
    return user


async def _category(session: AsyncSession, category_id: int) -> Category:
    category = await crud.get_category(session, category_id)
    if category is None:
        raise NotFoundError("Категорію не знайдено.")
    return category


TYPE_NAMES = {INCOME: "дохід", EXPENSE: "витрата"}


def _check_category_type(category: Category, type_: str | None) -> None:
    """Якщо тип операції вказано (сайт надсилає його з форми) — категорія має йому відповідати."""
    if type_ is None:
        return
    rules.check_operation_type(type_)
    if category.type != type_:
        raise ValidationError(
            f"Категорія «{category.name}» — це {TYPE_NAMES[category.type]}, "
            f"а операція — {TYPE_NAMES[type_]}. Оберіть іншу категорію."
        )


async def _transaction(session: AsyncSession, transaction_id: int, owner_id: int | None) -> Transaction:
    transaction = await crud.get_transaction(session, transaction_id, owner_id)
    if transaction is None:
        raise NotFoundError("Операцію не знайдено.")
    return transaction


async def _save_car(session: AsyncSession, car: Car, **fields) -> None:
    """Записує поля авто. VIN унікальний — якщо такий уже є, повертаємо зрозумілу помилку."""
    try:
        # Точка відкату (SAVEPOINT): помилка VIN скасовує лише цей запис, а не всю сесію.
        # Поля змінюємо всередині неї — інакше SQLAlchemy записав би їх ще до точки відкату.
        async with session.begin_nested():
            for name, value in fields.items():
                setattr(car, name, value)
            session.add(car)
            await session.flush()
    except IntegrityError as error:
        raise ConflictError(f"Авто з VIN {fields.get('vin')} уже є в базі.") from error


# ---------- Авто ----------


# «Не змінювати»: значення за замовчуванням, щоб зміна, наприклад, лише року не стирала пробіг
KEEP = object()


async def create_car(
    session: AsyncSession,
    owner_id: int,
    brand: str,
    model: str,
    year: int,
    vin: str | None,
    mileage: int | None = None,
) -> Car:
    """Нове авто користувача owner_id."""
    brand, model, year, vin = rules.check_car(brand, model, year, vin)
    mileage = rules.check_mileage(mileage)
    await _user(session, owner_id)
    car = Car(user_id=owner_id)
    await _save_car(session, car, brand=brand, model=model, year=year, vin=vin, mileage=mileage)
    return car


async def update_car(
    session: AsyncSession,
    car_id: int,
    brand: str,
    model: str,
    year: int,
    vin: str | None,
    owner_id: int | None = None,
    new_owner_id: int | None = None,
    mileage=KEEP,
) -> Car:
    """Змінює марку, модель, рік, VIN і пробіг; суми операцій не змінюються.

    mileage — не передали: пробіг лишається як був; None — стерти; число — новий пробіг.
    new_owner_id — передати авто іншому користувачу (лише web-адмінка). Операції авто
    переходять разом з ним: вони завжди належать власнику авто.
    """
    brand, model, year, vin = rules.check_car(brand, model, year, vin)
    car = await _car(session, car_id, owner_id, lock=True)
    fields = {"brand": brand, "model": model, "year": year, "vin": vin}
    if mileage is not KEEP:
        fields["mileage"] = rules.check_mileage(mileage)
    if new_owner_id is not None and new_owner_id != car.user_id:
        await _user(session, new_owner_id)
        fields["user_id"] = new_owner_id
    await _save_car(session, car, **fields)
    if "user_id" in fields:
        await session.execute(
            update(Transaction).where(Transaction.car_id == car.id).values(user_id=new_owner_id)
        )
    return car


async def delete_car(session: AsyncSession, car_id: int, owner_id: int | None = None) -> int:
    """Видаляє авто разом з усіма його операціями. Повертає, скільки операцій видалено.

    Перед викликом бот і сайт показують попередження з кількістю операцій
    (crud.count_car_transactions).
    """
    car = await _car(session, car_id, owner_id, lock=True)
    result = await session.execute(delete(Transaction).where(Transaction.car_id == car.id))
    await session.delete(car)
    await session.flush()
    return result.rowcount


# ---------- Операції ----------


async def create_transaction(
    session: AsyncSession,
    *,
    car_id: int,
    category_id: int,
    operation_date: date,
    amount: Decimal,
    currency: str,
    description: str | None,
    type_: str | None = None,
    owner_id: int | None = None,
) -> Transaction:
    """Нова операція: витрата або продаж — залежно від типу категорії.

    type_ — тип, який обрали у формі (income/expense); категорія має йому відповідати.
    Курс НБУ на дату операції фіксується назавжди, суми в гривнях і доларах — теж.
    """
    if type_ is not None:
        rules.check_operation_type(type_)
    amount = rules.check_amount(amount)
    currency = rules.check_currency(currency)
    operation_date = rules.check_operation_date(operation_date)
    description = rules.check_description(description)

    # Курс — до запитів у базу: сайт НБУ може відповідати кілька секунд
    usd_rate = await usd_rate_on(operation_date)

    category = await _category(session, category_id)
    _check_category_type(category, type_)
    # lock=True: поки записуємо, інший продаж цього авто чекає
    car = await _car(session, car_id, owner_id, lock=True)
    if category.type == INCOME and await crud.car_is_sold(session, car.id):
        raise ConflictError(ALREADY_SOLD)

    # Операція належить власнику авто — і коли її записали в боті, і на сайті
    return await crud.add_transaction(
        session, car.user_id, car.id, category.id,
        operation_date, amount, currency, usd_rate, description,
    )


async def update_transaction(
    session: AsyncSession,
    transaction_id: int,
    *,
    car_id: int,
    category_id: int,
    operation_date: date,
    amount: Decimal,
    currency: str,
    description: str | None,
    type_: str | None = None,
    owner_id: int | None = None,
) -> Transaction:
    """Змінює операцію. Передаються всі поля — і змінені, і ті, що лишаються як були.

    - Тип не змінюється: витрата лишається витратою, продаж — продажем.
    - Нова дата → новий курс НБУ на цю дату. Та сама дата → курс лишається, перераховуються
      лише суми (якщо змінили суму чи валюту).
    - Продаж можна перенести на інше авто, лише якщо те ще не продане.
    """
    if type_ is not None:
        rules.check_operation_type(type_)
    amount = rules.check_amount(amount)
    currency = rules.check_currency(currency)
    operation_date = rules.check_operation_date(operation_date)
    description = rules.check_description(description)

    transaction = await _transaction(session, transaction_id, owner_id)
    if operation_date == transaction.operation_date:
        usd_rate = transaction.usd_rate
    else:
        usd_rate = await usd_rate_on(operation_date)

    old_category = await _category(session, transaction.category_id)
    category = await _category(session, category_id)
    _check_category_type(category, type_)
    if category.type != old_category.type:
        raise ValidationError(
            "Тип операції змінити не можна: витрата лишається витратою, продаж — продажем. "
            "Видаліть операцію і створіть нову."
        )

    car = await _car(session, car_id, owner_id, lock=True)
    if category.type == INCOME and await crud.car_is_sold(
        session, car.id, exclude_transaction_id=transaction.id
    ):
        raise ConflictError("Це авто вже продано — на нього не можна перенести ще один продаж.")

    amount_uah, amount_usd = nbu.to_uah_usd(amount, currency, usd_rate)
    transaction.user_id = car.user_id
    transaction.car_id = car.id
    transaction.category_id = category.id
    transaction.operation_date = operation_date
    transaction.amount = amount
    transaction.currency = currency
    transaction.usd_rate = usd_rate
    transaction.amount_uah = amount_uah
    transaction.amount_usd = amount_usd
    transaction.description = description
    await session.flush()
    return transaction


async def delete_transaction(
    session: AsyncSession, transaction_id: int, owner_id: int | None = None
) -> Transaction:
    """Видаляє операцію. Якщо це був продаж — авто знову стає непроданим.

    Повертає видалену операцію, щоб показати, що саме видалено.
    """
    transaction = await _transaction(session, transaction_id, owner_id)
    await session.delete(transaction)
    await session.flush()
    return transaction


# ---------- Фото авто ----------


async def set_car_photo(
    session: AsyncSession, car_id: int, data: bytes, owner_id: int | None = None
) -> CarPhoto:
    """Зберігає головне фото авто (замінює попереднє). Фото стискається й очищається
    від службових даних (EXIF, геолокація) — app/photos.py."""
    car = await _car(session, car_id, owner_id)
    # Обробка картинки — робота для процесора: в окремому потоці, щоб не зупиняти бота й API
    processed = await asyncio.to_thread(photos.process_photo, data)
    values = {
        "content": processed.content,
        "content_type": processed.content_type,
        "width": processed.width,
        "height": processed.height,
        "size_bytes": len(processed.content),
    }
    # Одне фото на авто: є — замінюємо, немає — додаємо (одним запитом)
    stmt = (
        pg_insert(CarPhoto)
        .values(car_id=car.id, **values)
        .on_conflict_do_update(index_elements=[CarPhoto.car_id], set_={**values, "updated_at": func.now()})
        .returning(CarPhoto)
        .execution_options(populate_existing=True)
    )
    try:
        return (await session.scalars(stmt)).one()
    except IntegrityError as error:  # авто видалили, поки обробляли фото
        raise NotFoundError("Авто не знайдено.") from error


async def delete_car_photo(session: AsyncSession, car_id: int, owner_id: int | None = None) -> bool:
    """Видаляє фото авто. Повертає, чи було фото."""
    car = await _car(session, car_id, owner_id)
    result = await session.execute(delete(CarPhoto).where(CarPhoto.car_id == car.id))
    return result.rowcount > 0


async def get_car_photo(session: AsyncSession, car_id: int, owner_id: int | None = None) -> CarPhoto | None:
    """Фото авто разом із вмістом (для показу). None — фото ще немає."""
    car = await _car(session, car_id, owner_id)
    return await session.get(CarPhoto, car.id)
