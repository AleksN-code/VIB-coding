"""Telegram-бот на aiogram 3: облік витрат і продажу авто."""

import asyncio
import io
import logging
import os
import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BotCommand, BufferedInputFile, CallbackQuery, Message, User as TgUser
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder
from dotenv import load_dotenv

from app import ai, ai_actions, chat, crud, db, photos, rules, services, web_login
from app.crud import CarSummary
from app.errors import AppError, ConflictError, RateUnavailableError, ValidationError
from app.models import EXPENSE, INCOME, SALE_CATEGORY, Car, Category, Transaction
# Дати операцій — за київським часом; правила перевірки — спільні з web-адмінкою
from app.rules import kyiv_today

# Читає змінні з файлу .env (якщо він є) у змінні середовища.
# У Docker файлу .env немає — там змінні передає docker-compose.
load_dotenv()

logger = logging.getLogger(__name__)

dp = Dispatcher()


# ---------- Меню й тексти ----------

# Кнопки головного меню (внизу екрана замість клавіатури)
BTN_ADD_CAR = "🚗 Додати авто"
BTN_CARS = "📋 Мої авто"
BTN_EXPENSE = "💸 Додати витрату"
BTN_SALE = "💰 Продаж авто"
BTN_HELP = "❓ Допомога"
MENU_BUTTONS = [BTN_ADD_CAR, BTN_CARS, BTN_EXPENSE, BTN_SALE, BTN_HELP]


def main_menu():
    keyboard = ReplyKeyboardBuilder()
    for text in MENU_BUTTONS:
        keyboard.button(text=text)
    keyboard.adjust(2, 2, 1)
    return keyboard.as_markup(
        resize_keyboard=True,  # компактні кнопки, а не на пів екрана
        is_persistent=True,  # меню не ховається після натискання
        input_field_placeholder="Оберіть дію в меню",
    )


# Команди для кнопки «Меню» в Telegram (біля поля вводу)
BOT_COMMANDS = [
    BotCommand(command="start", description="Головне меню"),
    BotCommand(command="addcar", description="Додати авто"),
    BotCommand(command="cars", description="Мої авто"),
    BotCommand(command="expense", description="Додати витрату"),
    BotCommand(command="sell", description="Продаж авто"),
    BotCommand(command="cancel", description="Скасувати поточну дію"),
    BotCommand(command="help", description="Допомога"),
]

COMMANDS_TEXT = (
    "Користуйтеся кнопками внизу екрана:\n"
    f"{BTN_ADD_CAR} — нове авто\n"
    f"{BTN_EXPENSE} — витрата на авто\n"
    f"{BTN_SALE} — дохід від продажу\n"
    f"{BTN_CARS} — витрати, продаж і прибуток по кожному авто; "
    "там же можна змінити чи видалити авто та його операції\n"
    f"{BTN_HELP}\n\n"
    "Скасувати будь-яку дію — /cancel"
)

AMOUNT_HELP = (
    "Не вдалося розпізнати суму. Напишіть число без пробілів, "
    "за потреби — з копійками, і опис через пробіл:\n"
    "450 заміна фар\n"
    "1250,50 доставка з Польщі"
)

ADDCAR_HELP = (
    "🚗 Напишіть марку, модель, рік і за бажанням пробіг (км) та VIN, наприклад:\n"
    "BMW X5 2018\n"
    "BMW X5 2018 125000\n"
    "Audi A6 Avant 2019 87000 WAUZZZ4G0KN012345\n\n"
    "Марка — одне слово (якщо з двох — через дефіс: Land-Rover).\n"
    "Пробіг — числом без пробілів. Пробіг, VIN і фото можна додати й пізніше: "
    "📋 Мої авто → авто → ✏️ Змінити авто / 📷 Фото авто.\n"
    "Скасувати — /cancel"
)

# Пробіг у тексті: 125000 або 125000км (до 7 цифр — довше вже схоже на VIN)
MILEAGE_RE = re.compile(r"^(\d{1,7})\s*(км|km)?$", re.IGNORECASE)

DATE_HELP = "✏️ Напишіть дату у форматі ДД.ММ.РРРР, наприклад 18.11.2026"

CATEGORY_ICONS = {
    "Купівля авто": "🛒",
    "Доставка": "🚚",
    "Розмитнення": "🛃",
    "Ремонт": "🔧",
    "Запчастини": "⚙️",
    "Інше": "📦",
    SALE_CATEGORY: "💰",
}

CURRENCY_BUTTONS = {"UAH": "₴ Гривня", "USD": "$ Долар"}
CURRENCY_IN = {"UAH": "у гривнях", "USD": "у доларах"}

# Вид операції в одному спільному сценарії
KIND_EXPENSE = "expense"
KIND_SALE = "sale"

# Формат тексту в чаті. Самі правила (сума > 0, дата не в майбутньому, VIN тощо) — в app/rules.py.
# Сума: ціле число або з 1–2 знаками після крапки чи коми, до 10 цифр перед ними
AMOUNT_RE = re.compile(r"^\d{1,10}([.,]\d{1,2})?$")
# Дата: 25.11.2026 (також 25-11-2026, 25/11/2026)
DATE_RE = re.compile(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{4})$")


class AddCarForm(StatesGroup):
    """Додавання авто: бот чекає повідомлення з даними авто."""

    entering_car = State()


class OperationForm(StatesGroup):
    """Кроки запису операції.

    Витрата: авто → категорія → дата → валюта → сума.
    Продаж:  авто → дата → валюта → сума.
    """

    choosing_car = State()
    choosing_category = State()
    choosing_date = State()
    entering_date = State()
    choosing_currency = State()
    entering_amount = State()


# ---------- Форматування ----------


def format_money(amount: Decimal) -> str:
    """Сума для показу — до цілого числа: 1234.5 → '1 235'.

    У базі суми зберігаються з копійками; округлюємо лише те, що бачить користувач.
    """
    whole = amount.quantize(Decimal("1"), ROUND_HALF_UP)
    return f"{whole:,}".replace(",", " ")


def format_rate(rate: Decimal) -> str:
    """Курс для показу — 2 знаки після коми: 45.0811 → '45.08'. У базі — 4 знаки, як у НБУ."""
    return str(rate.quantize(Decimal("0.01"), ROUND_HALF_UP))


def uah_usd(uah: Decimal, usd: Decimal) -> str:
    return f"{format_money(uah)} грн (${format_money(usd)})"


def signed_uah_usd(uah: Decimal, usd: Decimal) -> str:
    """Прибуток зі знаком: +351 000 грн (+$7 934)."""

    def sign(value: Decimal) -> str:
        return "+" if value > 0 else "−" if value < 0 else ""

    return f"{sign(uah)}{format_money(abs(uah))} грн ({sign(usd)}${format_money(abs(usd))})"


def car_title(car: Car) -> str:
    return f"{car.brand} {car.model} {car.year}"


def format_km(mileage: int) -> str:
    return f"{mileage:,} км".replace(",", " ")


def car_title_full(car: Car) -> str:
    """Назва, рік і пробіг поруч: 'BMW X6 2020 · 125 000 км'."""
    return car_title(car) + (f" · {format_km(car.mileage)}" if car.mileage is not None else "")


def category_label(name: str) -> str:
    return f"{CATEGORY_ICONS.get(name, '•')} {name}"


def car_card(car: Car, summary: CarSummary) -> str:
    """Картка авто для «Мої авто»."""
    lines = [f"🚗 {car_title_full(car)}"]
    if car.vin:
        lines.append(f"🔖 VIN: {car.vin}")
    if summary.sold:
        lines.append(f"✅ Продано {summary.sale_date:%d.%m.%Y}")
    else:
        lines.append("🛠 В роботі")
    lines.append(f"💸 Витрати: {uah_usd(summary.expenses_uah, summary.expenses_usd)}")
    if summary.sold:
        lines.append(f"💰 Продаж: {uah_usd(summary.income_uah, summary.income_usd)}")
        icon, word = ("📈", "Прибуток") if summary.profit_uah >= 0 else ("📉", "Збиток")
        lines.append(f"{icon} {word}: {signed_uah_usd(summary.profit_uah, summary.profit_usd)}")
    return "\n".join(lines)


# ---------- Розбір введеного тексту ----------


def parse_mileage(text: str) -> int | None:
    """'125000' або '125000км' → 125000; інакше None (це не пробіг)."""
    match = MILEAGE_RE.match(text.strip())
    return int(match[1]) if match else None


def parse_car(args: str | None) -> tuple[str, str, int, str | None, int | None] | str:
    """Розбирає 'BMW X5 2018 [пробіг] [VIN]'. Повертає (марка, модель, рік, VIN, пробіг) або текст помилки."""
    parts = (args or "").split()
    # Рік — перше чотиризначне число після марки й хоча б одного слова моделі
    year_index = next(
        (i for i, part in enumerate(parts) if i >= 2 and part.isdigit() and len(part) == 4),
        None,
    )
    # Після року — щонайбільше два значення: пробіг і VIN, у будь-якому порядку
    if year_index is None or len(parts) > year_index + 3:
        return ADDCAR_HELP

    brand = parts[0]
    model = " ".join(parts[1:year_index])
    year = int(parts[year_index])
    vin = mileage = None
    for part in parts[year_index + 1:]:
        km = parse_mileage(part)
        if km is not None and mileage is None:
            mileage = km
        elif vin is None:
            vin = part
        else:
            return ADDCAR_HELP
    try:
        brand, model, year, vin = rules.check_car(brand, model, year, vin)
        mileage = rules.check_mileage(mileage)
    except ValidationError as error:
        return error.message
    return brand, model, year, vin, mileage


def parse_amount(text: str) -> tuple[Decimal, str | None] | str:
    """Розбирає '450 заміна фар' або '1250,50'. Повертає (сума, опис) або текст помилки."""
    parts = text.strip().split(maxsplit=1)
    if not parts or not AMOUNT_RE.match(parts[0]):
        return AMOUNT_HELP
    description = parts[1].strip() if len(parts) > 1 else None

    # '1 200 ремонт' — схоже на суму з пробілом між тисячами, а не 1 і опис '200 ремонт'
    if description and re.match(r"^\d{3}\b", description):
        return "Схоже, сума написана з пробілом. Напишіть її разом: 1200 ремонт"

    try:
        amount = rules.check_amount(Decimal(parts[0].replace(",", ".")))
        description = rules.check_description(description)
    except ValidationError as error:
        return error.message
    return amount, description


def parse_date(text: str) -> date | str:
    """Розбирає '25.11.2026'. Повертає дату або текст помилки."""
    match = DATE_RE.match(text.strip())
    if not match:
        return DATE_HELP
    try:
        day = date(int(match[3]), int(match[2]), int(match[1]))
    except ValueError:
        return f"Такої дати не існує. {DATE_HELP}"
    try:
        return rules.check_operation_date(day)
    except ValidationError as error:
        return error.message


# ---------- Клавіатури кроків ----------


def cancel_keyboard() -> InlineKeyboardBuilder:
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="✖ Скасувати", callback_data="op_cancel")
    return keyboard


def date_keyboard():
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="📅 Сьогодні", callback_data="op_date:today")
    keyboard.button(text="📅 Вчора", callback_data="op_date:yesterday")
    keyboard.button(text="✏️ Інша дата", callback_data="op_date:other")
    keyboard.button(text="✖ Скасувати", callback_data="op_cancel")
    keyboard.adjust(2, 1, 1)
    return keyboard.as_markup()


def currency_keyboard():
    keyboard = InlineKeyboardBuilder()
    for code, text in CURRENCY_BUTTONS.items():
        keyboard.button(text=text, callback_data=f"op_cur:{code}")
    keyboard.button(text="✖ Скасувати", callback_data="op_cancel")
    keyboard.adjust(2, 1)
    return keyboard.as_markup()


def operation_header(data: dict) -> str:
    """Що вже обрано на попередніх кроках — показуємо над кожним наступним кроком."""
    title = "💸 Нова витрата" if data["kind"] == KIND_EXPENSE else "💰 Продаж авто"
    lines = [title, ""]
    if "car_title" in data:
        lines.append(f"🚗 {data['car_title']}")
    if "category_name" in data:
        lines.append(category_label(data["category_name"]))
    if "op_date" in data:
        lines.append(f"📅 {date.fromisoformat(data['op_date']):%d.%m.%Y}")
    if "currency" in data:
        lines.append(CURRENCY_BUTTONS[data["currency"]])
    return "\n".join(lines)


async def get_db_user(session, tg_user: TgUser):
    return await crud.get_or_create_user(
        session, tg_user.id, tg_user.username, tg_user.first_name
    )


# ---------- Вхід на сайт через бота (app/web_login.py) ----------


class LoginCb(CallbackData, prefix="login"):
    """Кнопки запиту на вхід на сайт. action: ok — підтвердити, no — «Це не я»."""

    action: str
    request_id: int


@dp.message(CommandStart(deep_link=True, magic=F.args.startswith(web_login.START_PREFIX)))
async def cmd_start_login(message: Message, command: CommandObject, state: FSMContext) -> None:
    """Сайт відкрив посилання t.me/<бот>?start=login_<секрет> — питаємо, чи це справді ви."""
    await state.clear()
    tg = message.from_user
    try:
        request_id, code = await web_login.open_request(
            command.args[len(web_login.START_PREFIX):], tg.id, tg.username, tg.first_name
        )
    except web_login.LoginError as error:
        await message.answer(f"🔑 {error.message}", reply_markup=main_menu())
        return
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="✅ Підтвердити вхід", callback_data=LoginCb(action="ok", request_id=request_id))
    keyboard.button(text="❌ Це не я", callback_data=LoginCb(action="no", request_id=request_id))
    keyboard.adjust(1)
    await message.answer(
        "🔑 Вхід на сайт Car Finance\n\n"
        f"Код перевірки: {code}\n\n"
        "Підтверджуйте, лише якщо ви щойно натиснули «Увійти через Telegram» на сайті й бачите там "
        "цей самий код. Код інший або ви нічого не натискали — це чужа спроба увійти під вашим "
        "акаунтом: натисніть «Це не я».",
        reply_markup=keyboard.as_markup(),
    )


@dp.callback_query(LoginCb.filter())
async def login_button(callback: CallbackQuery, callback_data: LoginCb) -> None:
    confirm = callback_data.action == "ok"
    try:
        await web_login.decide(callback_data.request_id, callback.from_user.id, confirm)
    except web_login.LoginError as error:
        await safe_edit(callback.message, f"🔑 {error.message}")
        await callback.answer()
        return
    await safe_edit(
        callback.message,
        "✅ Вхід підтверджено — поверніться на сайт, він відкриється сам."
        if confirm
        else "❌ Вхід відхилено — на сайт ніхто не увійшов.",
    )
    await callback.answer()


# ---------- Загальні команди ----------


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    logger.info("Команда /start від user_id=%s", message.from_user.id if message.from_user else None)
    await state.clear()
    await message.answer(
        f"👋 Привіт! Я рахую витрати, продаж і прибуток по кожному авто.\n\n{COMMANDS_TEXT}",
        reply_markup=main_menu(),
    )


@dp.message(Command("help"))
@dp.message(F.text == BTN_HELP)
async def cmd_help(message: Message, state: FSMContext) -> None:
    logger.info("Команда /help від user_id=%s", message.from_user.id if message.from_user else None)
    await state.clear()
    await message.answer(
        "❓ Як користуватися\n\n"
        f"1. {BTN_ADD_CAR} — марка, модель, рік.\n"
        f"2. {BTN_EXPENSE} — авто → категорія → дата → валюта → сума й опис.\n"
        f"3. {BTN_SALE} — авто → дата продажу → валюта → сума.\n"
        f"4. {BTN_CARS} — витрати, продаж і прибуток по кожному авто.\n"
        f"5. Змінити чи видалити операцію: {BTN_CARS} → авто → «📄 Операції» → операція → "
        "«✏️ Змінити» або «🗑 Видалити».\n"
        f"6. Змінити чи видалити авто: {BTN_CARS} → авто → «✏️ Змінити авто» або «🗑 Видалити авто».\n"
        f"7. AI-аналіз (Gemini): {BTN_CARS} → авто → «🤖 AI-аналіз» або «🤖 AI-аналіз усіх авто» — "
        "висновок, основні витрати, ризики й поради.\n"
        f"8. Чат з AI: {BTN_CARS} → авто → «💬 Чат з AI» (або «💬 Чат з AI про всі авто»). Питайте "
        "звичайними повідомленнями: «Які найбільші витрати?», «А за листопад?». AI пам'ятає попередні "
        "питання розмови. Може запропонувати нову витрату чи зміну витрати («Додай витрату 1500 грн "
        "на мийку») — запис лише після вашого «✅ Підтвердити». Може запропонувати й видалити витрату — "
        "кожну окремо, після вашого «🗑 Видалити». Продаж і авто AI не чіпає.\n\n"
        "Суму можна вводити в гривнях або доларах — друга валюта рахується "
        "за офіційним курсом НБУ на дату операції.\n\n"
        "Скасувати будь-яку дію — /cancel",
        reply_markup=main_menu(),
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    if await state.get_state() is None:
        await message.answer("Нічого скасовувати.")
        return
    await state.clear()
    await message.answer("✖ Скасовано.")


# ---------- Авто ----------


@dp.message(Command("addcar"))
@dp.message(F.text == BTN_ADD_CAR)
async def cmd_addcar(
    message: Message, state: FSMContext, command: CommandObject | None = None
) -> None:
    await state.clear()
    if command is None or not command.args:
        # Кнопка або команда без даних — дані авто чекаємо наступним повідомленням
        await state.set_state(AddCarForm.entering_car)
        await message.answer(ADDCAR_HELP)
        return
    await save_car(message, command.args, state)


# Текст із кнопок меню — не дані авто: його обробляють обробники кнопок
@dp.message(AddCarForm.entering_car, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_BUTTONS))
async def addcar_enter_data(message: Message, state: FSMContext) -> None:
    await save_car(message, message.text, state)


async def save_car(message: Message, text: str, state: FSMContext) -> None:
    """Розбирає дані авто й зберігає його. При помилці лишає користувача на цьому кроці."""
    parsed = parse_car(text)
    if isinstance(parsed, str):
        await state.set_state(AddCarForm.entering_car)
        await message.answer(parsed if parsed != ADDCAR_HELP else "Не вдалося розібрати.\n\n" + ADDCAR_HELP)
        return
    brand, model, year, vin, mileage = parsed

    async with db.session_factory() as session:
        user = await get_db_user(session, message.from_user)
        try:
            car = await services.create_car(session, user.id, brand, model, year, vin, mileage=mileage)
        except AppError as error:
            await state.set_state(AddCarForm.entering_car)
            await message.answer(f"{error.message} Перевірте дані або /cancel")
            return
        await session.commit()

    await state.clear()
    logger.info("Додано авто car_id=%s від user_id=%s", car.id, message.from_user.id)
    await message.answer(
        f"✅ Авто додано\n\n🚗 {car_title_full(car)}"
        + (f"\n🔖 VIN: {car.vin}" if car.vin else "")
        + f"\n\nТепер можна записувати витрати: {BTN_EXPENSE}"
        + f"\nФото авто: {BTN_CARS} → авто → 📷 Фото авто"
    )


@dp.message(Command("cars"))
@dp.message(F.text == BTN_CARS)
async def cmd_cars(message: Message, state: FSMContext) -> None:
    await state.clear()
    text, markup = await cars_overview(message.from_user)
    await message.answer(text, reply_markup=markup)


# ---------- Запис операції: витрата або продаж ----------


@dp.message(Command("expense"))
@dp.message(F.text == BTN_EXPENSE)
async def cmd_expense(message: Message, state: FSMContext) -> None:
    await start_operation(message, state, KIND_EXPENSE)


@dp.message(Command("sell"))
@dp.message(F.text == BTN_SALE)
async def cmd_sell(message: Message, state: FSMContext) -> None:
    await start_operation(message, state, KIND_SALE)


async def start_operation(message: Message, state: FSMContext, kind: str) -> None:
    """Крок 1: вибір авто."""
    await state.clear()
    async with db.session_factory() as session:
        user = await get_db_user(session, message.from_user)
        cars = await crud.list_cars(session, user.id)
        summaries = [await crud.car_summary(session, car.id) for car in cars]
        await session.commit()

    if not cars:
        await state.set_state(AddCarForm.entering_car)
        await message.answer(f"Спершу додайте авто.\n\n{ADDCAR_HELP}")
        return

    keyboard = InlineKeyboardBuilder()
    for car, summary in zip(cars, summaries):
        if kind == KIND_SALE and summary.sold:
            continue  # продане авто вдруге не продаємо
        label = f"🚗 {car_title(car)}" + (" · ✅ продано" if summary.sold else "")
        keyboard.button(text=label, callback_data=f"op_car:{car.id}")
    if kind == KIND_SALE and all(summary.sold for summary in summaries):
        await message.answer(f"✅ Усі ваші авто вже продані. Нове авто — {BTN_ADD_CAR}")
        return
    keyboard.button(text="✖ Скасувати", callback_data="op_cancel")
    keyboard.adjust(1)

    await state.set_state(OperationForm.choosing_car)
    await state.update_data(kind=kind)
    question = "Оберіть авто:" if kind == KIND_EXPENSE else "Яке авто продано?"
    await message.answer(
        f"{operation_header({'kind': kind})}\n\n{question}", reply_markup=keyboard.as_markup()
    )


@dp.callback_query(F.data == "op_cancel")
async def operation_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.message.edit_text("✖ Скасовано.")
    await callback.answer()


@dp.callback_query(OperationForm.choosing_car, F.data.startswith("op_car:"))
async def operation_choose_car(callback: CallbackQuery, state: FSMContext) -> None:
    """Крок 2: категорія (для витрати) або одразу дата (для продажу)."""
    car_id = int(callback.data.split(":", 1)[1])
    data = await state.get_data()

    async with db.session_factory() as session:
        user = await get_db_user(session, callback.from_user)
        # Перевіряємо, що авто належить саме цьому користувачу
        car = await crud.get_car(session, car_id, owner_id=user.id)
        summary = await crud.car_summary(session, car_id) if car else None
        categories = await crud.list_categories(session, EXPENSE)
        await session.commit()

    if car is None:
        await state.clear()
        await callback.message.edit_text("Авто не знайдено. Почніть заново.")
        await callback.answer()
        return
    if data["kind"] == KIND_SALE and summary.sold:
        await callback.answer("Це авто вже продано", show_alert=True)
        return

    await state.update_data(car_id=car.id, car_title=car_title(car))
    data = await state.get_data()

    if data["kind"] == KIND_EXPENSE:
        keyboard = InlineKeyboardBuilder()
        for category in categories:
            keyboard.button(text=category_label(category.name), callback_data=f"op_cat:{category.id}")
        keyboard.button(text="✖ Скасувати", callback_data="op_cancel")
        keyboard.adjust(2)
        await state.set_state(OperationForm.choosing_category)
        await callback.message.edit_text(
            f"{operation_header(data)}\n\nОберіть категорію:", reply_markup=keyboard.as_markup()
        )
    else:
        await state.set_state(OperationForm.choosing_date)
        await callback.message.edit_text(
            f"{operation_header(data)}\n\nДата продажу:", reply_markup=date_keyboard()
        )
    await callback.answer()


@dp.callback_query(OperationForm.choosing_category, F.data.startswith("op_cat:"))
async def operation_choose_category(callback: CallbackQuery, state: FSMContext) -> None:
    """Крок 3 (витрата): дата."""
    category_id = int(callback.data.split(":", 1)[1])
    async with db.session_factory() as session:
        category = await crud.get_category(session, category_id)

    if category is None or category.type != EXPENSE:
        await callback.answer("Категорію не знайдено", show_alert=True)
        return

    await state.update_data(category_id=category.id, category_name=category.name)
    await state.set_state(OperationForm.choosing_date)
    data = await state.get_data()
    await callback.message.edit_text(
        f"{operation_header(data)}\n\nДата витрати:", reply_markup=date_keyboard()
    )
    await callback.answer()


@dp.callback_query(OperationForm.choosing_date, F.data.startswith("op_date:"))
async def operation_choose_date(callback: CallbackQuery, state: FSMContext) -> None:
    choice = callback.data.split(":", 1)[1]
    if choice == "other":
        await state.set_state(OperationForm.entering_date)
        data = await state.get_data()
        await callback.message.edit_text(
            f"{operation_header(data)}\n\n{DATE_HELP}", reply_markup=cancel_keyboard().as_markup()
        )
        await callback.answer()
        return

    day = kyiv_today() if choice == "today" else kyiv_today() - timedelta(days=1)
    await state.update_data(op_date=day.isoformat())
    await state.set_state(OperationForm.choosing_currency)
    data = await state.get_data()
    await callback.message.edit_text(
        f"{operation_header(data)}\n\nУ якій валюті сума?", reply_markup=currency_keyboard()
    )
    await callback.answer()


@dp.message(OperationForm.entering_date, F.text, ~F.text.in_(MENU_BUTTONS))
async def operation_enter_date(message: Message, state: FSMContext) -> None:
    parsed = parse_date(message.text)
    if isinstance(parsed, str):
        await message.answer(parsed, reply_markup=cancel_keyboard().as_markup())
        return

    await state.update_data(op_date=parsed.isoformat())
    await state.set_state(OperationForm.choosing_currency)
    data = await state.get_data()
    await message.answer(
        f"{operation_header(data)}\n\nУ якій валюті сума?", reply_markup=currency_keyboard()
    )


@dp.callback_query(OperationForm.choosing_currency, F.data.startswith("op_cur:"))
async def operation_choose_currency(callback: CallbackQuery, state: FSMContext) -> None:
    currency = callback.data.split(":", 1)[1]
    if currency not in CURRENCY_BUTTONS:
        await callback.answer("Невідома валюта", show_alert=True)
        return

    await state.update_data(currency=currency)
    await state.set_state(OperationForm.entering_amount)
    data = await state.get_data()
    example = "450 заміна фар" if data["kind"] == KIND_EXPENSE else "1500000 продаж через OLX"
    if currency == "USD":
        example = "300 заміна фар" if data["kind"] == KIND_EXPENSE else "35000 продаж через OLX"
    await callback.message.edit_text(
        f"{operation_header(data)}\n\n"
        f"💵 Надішліть суму {CURRENCY_IN[currency]} і за бажанням опис, наприклад:\n{example}",
        reply_markup=cancel_keyboard().as_markup(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith(("op_", "exp_")))
async def operation_outdated_button(callback: CallbackQuery) -> None:
    """Кнопка зі старого повідомлення (наприклад, після перезапуску бота або іншого кроку)."""
    await callback.answer("Ця кнопка вже не діє. Почніть заново з меню.", show_alert=True)


@dp.message(OperationForm.entering_amount, F.text, ~F.text.in_(MENU_BUTTONS))
async def operation_enter_amount(message: Message, state: FSMContext) -> None:
    """Останній крок: сума й опис → спільна логіка (перевірка, курс НБУ, запис у базу)."""
    parsed = parse_amount(message.text)
    if isinstance(parsed, str):
        await message.answer(parsed, reply_markup=cancel_keyboard().as_markup())
        return
    amount, description = parsed

    data = await state.get_data()
    kind = data["kind"]
    operation_date = date.fromisoformat(data["op_date"])
    currency = data["currency"]

    async with db.session_factory() as session:
        user = await get_db_user(session, message.from_user)
        if kind == KIND_SALE:
            category = await crud.get_category_by_name(session, SALE_CATEGORY)
            category_id, category_name = category.id, category.name
        else:
            category_id, category_name = data["category_id"], data["category_name"]

        try:
            transaction = await services.create_transaction(
                session,
                car_id=data["car_id"],
                category_id=category_id,
                operation_date=operation_date,
                amount=amount,
                currency=currency,
                description=description,
                owner_id=user.id,
            )
        except RateUnavailableError as error:
            # Курс НБУ тимчасово недоступний — лишаємо на цьому кроці, можна надіслати ще раз
            await message.answer(f"⚠️ {error.message}\nНадішліть суму ще раз або скасуйте — /cancel")
            return
        except AppError as error:
            # Авто не знайдено або вже продане — повторна спроба не допоможе
            await state.clear()
            icon = "✅" if isinstance(error, ConflictError) else "⚠️"
            await message.answer(f"{icon} {error.message}")
            return

        car = await crud.get_car(session, transaction.car_id)
        summary = await crud.car_summary(session, car.id)
        usd_rate = transaction.usd_rate
        await session.commit()

    await state.clear()
    logger.info(
        "Записано операцію kind=%s transaction_id=%s car_id=%s від user_id=%s",
        kind, transaction.id, car.id, message.from_user.id,
    )

    # Спершу — у валюті, в якій ввели суму
    if currency == "USD":
        amount_text = f"${format_money(transaction.amount_usd)} ({format_money(transaction.amount_uah)} грн)"
    else:
        amount_text = uah_usd(transaction.amount_uah, transaction.amount_usd)

    lines = [
        "✅ Витрату записано" if kind == KIND_EXPENSE else "✅ Продаж записано",
        "",
        f"🚗 {car_title(car)}",
        category_label(category_name),
        f"📅 {operation_date:%d.%m.%Y}",
        f"💵 {amount_text} · курс НБУ {format_rate(usd_rate)}",
    ]
    if description:
        lines.append(f"📝 {description}")
    lines += ["", "📊 Підсумок по авто", car_card(car, summary).split("\n", 1)[1]]
    # Звідси одразу можна перейти до операцій авто — наприклад, щоб виправити щойно записану
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="📄 Операції авто", callback_data=CarCb(action="ops", car_id=car.id))
    await message.answer("\n".join(lines), reply_markup=keyboard.as_markup())


# ---------- Мої авто → операції: перегляд, зміна, видалення ----------
#
# «📋 Мої авто» → авто → «📄 Операції» → операція → «✏️ Змінити» / «🗑 Видалити».
# Кнопки несуть номер авто чи операції (CallbackData), тому працюють і в старих повідомленнях:
# бот щоразу заново читає дані з бази й перевіряє, що авто чи операція — саме цього користувача.
# Зміни й видалення — через спільну логіку (app/services.py), як і на сайті.

OPS_PAGE_SIZE = 10
NOT_FOUND_CAR = "Авто не знайдено — можливо, його вже видалено."
NOT_FOUND_TX = "Операцію не знайдено — можливо, її вже видалено."


class CarCb(CallbackData, prefix="car"):
    """Кнопки авто.

    action: list — усі авто, show — картка авто, ops — операції (offset — сторінка),
    edit / field / cancel — зміна авто (value — поле), del / delok — видалення,
    ai / airun — AI-аналіз авто (показати збережений / запустити новий),
    aiall / aiallrun — AI-аналіз усіх авто користувача,
    chat / chatall — чат з AI про авто / про всі авто, chatnew / chatend — нова розмова / завершити чат,
    photo / photoset / photodel / photodelok — фото авто (показати, замінити, видалити).
    """

    action: str
    car_id: int = 0
    offset: int = 0
    # Порожнє значення aiogram читає як None, тому тип — «текст або None»
    value: str | None = None


class TxCb(CallbackData, prefix="tx"):
    """Кнопки операції. action: show, edit, field, date, cur, cat, car, cancel, del, delok."""

    action: str
    tx_id: int
    # Порожнє значення aiogram читає як None, тому тип — «текст або None»
    value: str | None = None


class ActCb(CallbackData, prefix="act"):
    """Кнопки картки дії, яку запропонував AI-чат. action: ok — підтвердити, no — скасувати."""

    action: str
    action_id: int


class EditTxForm(StatesGroup):
    """Зміна операції: бот чекає нове значення текстом."""

    entering_date = State()
    entering_amount = State()
    entering_description = State()


def tx_amount_text(t: Transaction) -> str:
    """Сума — спершу у валюті, в якій її ввели."""
    if t.currency == "USD":
        return f"${format_money(t.amount_usd)} ({format_money(t.amount_uah)} грн)"
    return uah_usd(t.amount_uah, t.amount_usd)


def tx_card(t: Transaction, category: Category, car: Car) -> str:
    kind = "💰 Продаж" if category.type == INCOME else "💸 Витрата"
    lines = [
        f"{kind} №{t.id}",
        "",
        f"🚗 {car_title(car)}",
        category_label(category.name),
        f"📅 {t.operation_date:%d.%m.%Y}",
        f"💵 {tx_amount_text(t)} · курс НБУ {format_rate(t.usd_rate)}",
    ]
    if t.description:
        lines.append(f"📝 {t.description}")
    return "\n".join(lines)


def tx_button_label(t: Transaction, category: Category) -> str:
    """Операція в списку: '10.11.26 · 🔧 Ремонт · 3 800 грн'."""
    amount = f"${format_money(t.amount_usd)}" if t.currency == "USD" else f"{format_money(t.amount_uah)} грн"
    return f"{t.operation_date:%d.%m.%y} · {category_label(category.name)} · {amount}"


def rows(*sizes: int) -> list[int]:
    """Розміри рядків кнопок без нулів — для InlineKeyboardBuilder.adjust."""
    return [size for size in sizes if size > 0]


async def safe_edit(message: Message, text: str, markup=None) -> None:
    """Змінює повідомлення з кнопками. Якщо нічого не змінилося, Telegram повертає помилку — пропускаємо її.

    Повідомлення з фото (фото авто) не можна перетворити на текстове — тоді прибираємо його
    й надсилаємо текст новим повідомленням.
    """
    if message.photo or message.document:
        try:
            await message.delete()
        except TelegramBadRequest:
            pass  # старе повідомлення (понад 48 год) Telegram видалити не дає — не страшно
        await message.answer(text, reply_markup=markup)
        return
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error):
            raise


async def cars_overview(tg_user: TgUser):
    """«📋 Мої авто»: картки всіх авто й кнопка для кожного."""
    async with db.session_factory() as session:
        user = await get_db_user(session, tg_user)
        cars = await crud.list_cars(session, user.id)
        summaries = [await crud.car_summary(session, car.id) for car in cars]
        await session.commit()

    if not cars:
        return f"У вас ще немає авто. Додати — {BTN_ADD_CAR}", None

    keyboard = InlineKeyboardBuilder()
    for car, summary in zip(cars, summaries):
        label = f"🚗 {car_title(car)}" + (" · ✅ продано" if summary.sold else "")
        keyboard.button(text=label, callback_data=CarCb(action="show", car_id=car.id))
    keyboard.button(text="🤖 AI-аналіз усіх авто", callback_data=CarCb(action="aiall"))
    keyboard.button(text="💬 Чат з AI про всі авто", callback_data=CarCb(action="chatall"))
    keyboard.adjust(1)
    cards = [car_card(car, summary) for car, summary in zip(cars, summaries)]
    text = (
        "📋 Ваші авто\n\n" + "\n\n".join(cards)
        + "\n\nОберіть авто, щоб переглянути, змінити чи видалити його операції:"
    )
    return text, keyboard.as_markup()


async def car_view(tg_user: TgUser, car_id: int):
    """Картка одного авто з кнопкою «Операції». None — авто немає або воно чуже."""
    async with db.session_factory() as session:
        user = await get_db_user(session, tg_user)
        car = await crud.get_car(session, car_id, owner_id=user.id)
        if car is None:
            return None
        summary = await crud.car_summary(session, car.id)
        count = await crud.count_car_transactions(session, car.id)
        await session.commit()

    keyboard = InlineKeyboardBuilder()
    keyboard.button(text=f"📄 Операції ({count})", callback_data=CarCb(action="ops", car_id=car.id))
    keyboard.button(text="🤖 AI-аналіз", callback_data=CarCb(action="ai", car_id=car.id))
    keyboard.button(text="💬 Чат з AI", callback_data=CarCb(action="chat", car_id=car.id))
    keyboard.button(text="📷 Фото авто", callback_data=CarCb(action="photo", car_id=car.id))
    keyboard.button(text="✏️ Змінити авто", callback_data=CarCb(action="edit", car_id=car.id))
    keyboard.button(text="🗑 Видалити авто", callback_data=CarCb(action="del", car_id=car.id))
    keyboard.button(text="⬅️ Усі авто", callback_data=CarCb(action="list"))
    keyboard.adjust(2, 2, 2, 1)
    return car_card(car, summary), keyboard.as_markup()


async def ops_view(tg_user: TgUser, car_id: int, offset: int):
    """Операції авто сторінками по OPS_PAGE_SIZE, нові зверху. None — авто немає або воно чуже."""
    async with db.session_factory() as session:
        user = await get_db_user(session, tg_user)
        car = await crud.get_car(session, car_id, owner_id=user.id)
        if car is None:
            return None
        total = await crud.count_car_transactions(session, car.id)
        # Сторінка могла зникнути (операції видалили) — показуємо останню наявну
        last_page_offset = (max(total, 1) - 1) // OPS_PAGE_SIZE * OPS_PAGE_SIZE
        offset = max(0, min(offset, last_page_offset))
        page = await crud.list_car_transactions(session, car.id, OPS_PAGE_SIZE, offset)
        await session.commit()

    keyboard = InlineKeyboardBuilder()
    for t, category in page:
        keyboard.button(text=tx_button_label(t, category), callback_data=TxCb(action="show", tx_id=t.id))
    nav = 0
    if offset > 0:
        keyboard.button(
            text="⬅️ Новіші",
            callback_data=CarCb(action="ops", car_id=car.id, offset=max(0, offset - OPS_PAGE_SIZE)),
        )
        nav += 1
    if offset + OPS_PAGE_SIZE < total:
        keyboard.button(
            text="Старіші ➡️", callback_data=CarCb(action="ops", car_id=car.id, offset=offset + OPS_PAGE_SIZE)
        )
        nav += 1
    keyboard.button(text="⬅️ До авто", callback_data=CarCb(action="show", car_id=car.id))
    keyboard.adjust(*rows(*[1] * len(page), nav, 1))

    if total == 0:
        text = f"📄 Операції · {car_title(car)}\n\nОперацій ще немає. Додати — {BTN_EXPENSE} або {BTN_SALE}"
    else:
        text = (
            f"📄 Операції · {car_title(car)}\n"
            f"Показано {offset + 1}–{offset + len(page)} з {total}, нові зверху.\n\n"
            "Оберіть операцію, щоб змінити чи видалити її:"
        )
    return text, keyboard.as_markup()


async def load_tx(session, tg_user: TgUser, tx_id: int):
    """Операція користувача з категорією й авто. None — операції немає або вона чужа."""
    user = await get_db_user(session, tg_user)
    t = await crud.get_transaction(session, tx_id, owner_id=user.id)
    if t is None:
        return None
    category = await crud.get_category(session, t.category_id)
    car = await crud.get_car(session, t.car_id)
    return user, t, category, car


def tx_actions_markup(t: Transaction):
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="✏️ Змінити", callback_data=TxCb(action="edit", tx_id=t.id))
    keyboard.button(text="🗑 Видалити", callback_data=TxCb(action="del", tx_id=t.id))
    keyboard.button(text="⬅️ До операцій", callback_data=CarCb(action="ops", car_id=t.car_id))
    keyboard.adjust(2, 1)
    return keyboard.as_markup()


def tx_edit_markup(t: Transaction, category: Category):
    """Що можна змінити. Категорію продажу не змінюємо — вона в нього одна."""
    fields = [("📅 Дата", "date"), ("💵 Сума", "amount"), ("💱 Валюта", "currency")]
    if category.type == EXPENSE:
        fields.append(("🏷 Категорія", "category"))
    fields += [("📝 Опис", "description"), ("🚗 Авто", "car")]

    keyboard = InlineKeyboardBuilder()
    for text, field in fields:
        keyboard.button(text=text, callback_data=TxCb(action="field", tx_id=t.id, value=field))
    keyboard.button(text="✅ Готово", callback_data=TxCb(action="show", tx_id=t.id))
    keyboard.adjust(*rows(*[2] * (len(fields) // 2), len(fields) % 2, 1))
    return keyboard.as_markup()


async def tx_view(tg_user: TgUser, tx_id: int, header: str | None = None, edit_menu: bool = False):
    """Картка операції: з кнопками дій або (edit_menu) з вибором, що змінити. None — операції немає."""
    async with db.session_factory() as session:
        loaded = await load_tx(session, tg_user, tx_id)
        await session.commit()
    if loaded is None:
        return None
    _, t, category, car = loaded

    text = tx_card(t, category, car)
    if header:
        text = f"{header}\n\n{text}"
    if edit_menu:
        text += (
            "\n\n✏️ Що змінити?\n"
            "Тип (витрата чи продаж) змінити не можна — для цього видаліть операцію і створіть нову."
        )
        return text, tx_edit_markup(t, category)
    return text, tx_actions_markup(t)


async def update_tx(tg_user: TgUser, tx_id: int, **changes) -> str | None:
    """Зберігає зміну через спільну логіку: решта полів — як були. Повертає текст помилки або None."""
    async with db.session_factory() as session:
        loaded = await load_tx(session, tg_user, tx_id)
        if loaded is None:
            return NOT_FOUND_TX
        user, t, _, _ = loaded
        values = {
            "car_id": t.car_id,
            "category_id": t.category_id,
            "operation_date": t.operation_date,
            "amount": t.amount,
            "currency": t.currency,
            "description": t.description,
        }
        values.update(changes)
        try:
            await services.update_transaction(session, tx_id, owner_id=user.id, **values)
        except AppError as error:
            return error.message
        await session.commit()
    logger.info(
        "Змінено операцію transaction_id=%s (%s) від user_id=%s", tx_id, ", ".join(changes), tg_user.id
    )
    return None


def cancel_edit_markup(tx_id: int):
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="✖ Скасувати", callback_data=TxCb(action="cancel", tx_id=tx_id))
    return keyboard.as_markup()


SAVED_HEADER = {
    "operation_date": "✅ Дату змінено",
    "amount": "✅ Суму змінено",
    "currency": "✅ Валюту змінено",
    "category_id": "✅ Категорію змінено",
    "description": "✅ Опис змінено",
    "car_id": "✅ Операцію перенесено на інше авто",
}


async def save_and_show(callback: CallbackQuery, tx_id: int, **changes) -> None:
    """Зміна з кнопки: зберегти й показати оновлену операцію з меню змін."""
    error = await update_tx(callback.from_user, tx_id, **changes)
    if error:
        await callback.answer(error, show_alert=True)
        return
    view = await tx_view(callback.from_user, tx_id, header=SAVED_HEADER[next(iter(changes))], edit_menu=True)
    if view is None:
        await callback.answer(NOT_FOUND_TX, show_alert=True)
        return
    await safe_edit(callback.message, *view)
    await callback.answer("Збережено")


async def answer_saved(message: Message, tx_id: int, field: str) -> None:
    """Зміна з тексту: нове повідомлення з оновленою операцією й меню змін."""
    view = await tx_view(message.from_user, tx_id, header=SAVED_HEADER[field], edit_menu=True)
    if view is None:
        await message.answer(NOT_FOUND_TX)
        return
    await message.answer(view[0], reply_markup=view[1])


# --- Авто й список операцій ---


@dp.callback_query(CarCb.filter(F.action == "list"))
async def cars_list_button(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    text, markup = await cars_overview(callback.from_user)
    await safe_edit(callback.message, text, markup)
    await callback.answer()


@dp.callback_query(CarCb.filter(F.action == "show"))
async def car_show_button(callback: CallbackQuery, callback_data: CarCb, state: FSMContext) -> None:
    await state.clear()
    view = await car_view(callback.from_user, callback_data.car_id)
    if view is None:
        await callback.answer(NOT_FOUND_CAR, show_alert=True)
        return
    await safe_edit(callback.message, *view)
    await callback.answer()


@dp.callback_query(CarCb.filter(F.action == "ops"))
async def car_ops_button(callback: CallbackQuery, callback_data: CarCb, state: FSMContext) -> None:
    await state.clear()
    view = await ops_view(callback.from_user, callback_data.car_id, callback_data.offset)
    if view is None:
        await callback.answer(NOT_FOUND_CAR, show_alert=True)
        return
    await safe_edit(callback.message, *view)
    await callback.answer()


# --- Авто: зміна й видалення ---


class EditCarForm(StatesGroup):
    """Зміна авто: бот чекає нове значення текстом."""

    entering_name = State()
    entering_year = State()
    entering_vin = State()
    entering_mileage = State()
    # Бот чекає фото авто
    waiting_photo = State()


def plural_uk(n: int, one: str, few: str, many: str) -> str:
    """1 операцію, 3 операції, 5 операцій (11–14 — завжди «many»)."""
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} {one}"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} {few}"
    return f"{n} {many}"


CAR_SAVED_HEADER = {
    "name": "✅ Марку й модель змінено",
    "year": "✅ Рік змінено",
    "vin": "✅ VIN змінено",
    "mileage": "✅ Пробіг змінено",
}


async def car_edit_view(tg_user: TgUser, car_id: int, header: str | None = None):
    """Картка авто з вибором, що змінити. None — авто немає або воно чуже."""
    async with db.session_factory() as session:
        user = await get_db_user(session, tg_user)
        car = await crud.get_car(session, car_id, owner_id=user.id)
        if car is None:
            return None
        summary = await crud.car_summary(session, car.id)
        await session.commit()

    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🏷 Марка й модель", callback_data=CarCb(action="field", car_id=car_id, value="name"))
    keyboard.button(text="📅 Рік", callback_data=CarCb(action="field", car_id=car_id, value="year"))
    keyboard.button(text="📏 Пробіг", callback_data=CarCb(action="field", car_id=car_id, value="mileage"))
    keyboard.button(text="🔖 VIN", callback_data=CarCb(action="field", car_id=car_id, value="vin"))
    keyboard.button(text="✅ Готово", callback_data=CarCb(action="show", car_id=car_id))
    keyboard.adjust(1, 2, 1, 1)

    text = f"{car_card(car, summary)}\n\n✏️ Що змінити в авто?\nВласника авто можна змінити на сайті."
    if header:
        text = f"{header}\n\n{text}"
    return text, keyboard.as_markup()


async def update_car_fields(tg_user: TgUser, car_id: int, **changes) -> str | None:
    """Зберігає зміну авто через спільну логіку: решта полів — як були. Повертає текст помилки або None."""
    async with db.session_factory() as session:
        user = await get_db_user(session, tg_user)
        car = await crud.get_car(session, car_id, owner_id=user.id)
        if car is None:
            return NOT_FOUND_CAR
        values = {"brand": car.brand, "model": car.model, "year": car.year, "vin": car.vin, "mileage": car.mileage}
        values.update(changes)
        try:
            await services.update_car(session, car_id, owner_id=user.id, **values)
        except AppError as error:
            return error.message
        await session.commit()
    logger.info("Змінено авто car_id=%s (%s) від user_id=%s", car_id, ", ".join(changes), tg_user.id)
    return None


def cancel_car_edit_markup(car_id: int):
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="✖ Скасувати", callback_data=CarCb(action="cancel", car_id=car_id))
    return keyboard.as_markup()


async def answer_car_saved(message: Message, car_id: int, field: str) -> None:
    view = await car_edit_view(message.from_user, car_id, header=CAR_SAVED_HEADER[field])
    if view is None:
        await message.answer(NOT_FOUND_CAR)
        return
    await message.answer(view[0], reply_markup=view[1])


@dp.callback_query(CarCb.filter(F.action.in_({"edit", "cancel"})))
async def car_edit_button(callback: CallbackQuery, callback_data: CarCb, state: FSMContext) -> None:
    """Меню «що змінити в авто» (cancel — скасувати введення тексту)."""
    await state.clear()
    view = await car_edit_view(callback.from_user, callback_data.car_id)
    if view is None:
        await callback.answer(NOT_FOUND_CAR, show_alert=True)
        return
    await safe_edit(callback.message, *view)
    await callback.answer()


CAR_FIELD_PROMPTS = {
    "name": (
        EditCarForm.entering_name,
        "🏷 Надішліть марку й модель, без року, наприклад:\nMercedes-Benz G 500\n\n"
        "Марка — перше слово (якщо з двох слів — через дефіс: Land-Rover).",
    ),
    "year": (EditCarForm.entering_year, "📅 Надішліть рік випуску, наприклад 2018"),
    "vin": (
        EditCarForm.entering_vin,
        "🔖 Надішліть VIN — 17 символів: латинські літери (без I, O, Q) і цифри.\n"
        "Щоб прибрати VIN — надішліть «-».",
    ),
    "mileage": (
        EditCarForm.entering_mileage,
        "📏 Надішліть пробіг у кілометрах, числом без пробілів, наприклад 125000.\n"
        "Щоб прибрати пробіг — надішліть «-».",
    ),
}


@dp.callback_query(CarCb.filter(F.action == "field"))
async def car_field_button(callback: CallbackQuery, callback_data: CarCb, state: FSMContext) -> None:
    """Вибрано поле авто — просимо надіслати нове значення текстом."""
    if callback_data.value not in CAR_FIELD_PROMPTS:
        await callback.answer("Це поле змінити не можна.", show_alert=True)
        return
    view = await car_view(callback.from_user, callback_data.car_id)
    if view is None:
        await callback.answer(NOT_FOUND_CAR, show_alert=True)
        return
    form_state, prompt = CAR_FIELD_PROMPTS[callback_data.value]
    await state.set_state(form_state)
    await state.update_data(car_id=callback_data.car_id)
    await safe_edit(callback.message, f"{view[0]}\n\n{prompt}", cancel_car_edit_markup(callback_data.car_id))
    await callback.answer()


async def save_car_field(message: Message, state: FSMContext, field: str, **changes) -> None:
    """Спільне для тексту: зберегти; при помилці — лишитися на кроці, щоб можна було виправити."""
    car_id = (await state.get_data())["car_id"]
    error = await update_car_fields(message.from_user, car_id, **changes)
    if error:
        await message.answer(f"⚠️ {error}", reply_markup=cancel_car_edit_markup(car_id))
        return
    await state.clear()
    await answer_car_saved(message, car_id, field)


@dp.message(EditCarForm.entering_name, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_BUTTONS))
async def car_enter_name(message: Message, state: FSMContext) -> None:
    parts = message.text.split()
    if len(parts) < 2:
        car_id = (await state.get_data())["car_id"]
        await message.answer(
            "Напишіть марку й модель через пробіл, наприклад: BMW X5",
            reply_markup=cancel_car_edit_markup(car_id),
        )
        return
    await save_car_field(message, state, "name", brand=parts[0], model=" ".join(parts[1:]))


@dp.message(EditCarForm.entering_year, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_BUTTONS))
async def car_enter_year(message: Message, state: FSMContext) -> None:
    text = message.text.strip()
    if not (text.isdigit() and len(text) == 4):
        car_id = (await state.get_data())["car_id"]
        await message.answer("Напишіть рік чотирма цифрами, наприклад 2018", reply_markup=cancel_car_edit_markup(car_id))
        return
    await save_car_field(message, state, "year", year=int(text))


@dp.message(EditCarForm.entering_vin, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_BUTTONS))
async def car_enter_vin(message: Message, state: FSMContext) -> None:
    text = message.text.strip()
    await save_car_field(message, state, "vin", vin=None if text == "-" else text)


@dp.message(EditCarForm.entering_mileage, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_BUTTONS))
async def car_enter_mileage(message: Message, state: FSMContext) -> None:
    text = message.text.strip()
    mileage = None if text == "-" else parse_mileage(text)
    if text != "-" and mileage is None:
        car_id = (await state.get_data())["car_id"]
        await message.answer(
            "Напишіть пробіг числом без пробілів, наприклад 125000", reply_markup=cancel_car_edit_markup(car_id)
        )
        return
    await save_car_field(message, state, "mileage", mileage=mileage)


# --- Фото авто ---
#
# Одне головне фото на авто, спільне з сайтом. Бот приймає фото (стиснуте Telegram)
# або файл-картинку; спільна логіка (app/photos.py) зменшує його й прибирає геолокацію.


def back_to_car_markup(car_id: int):
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="⬅️ До авто", callback_data=CarCb(action="show", car_id=car_id))
    return keyboard.as_markup()


def photo_actions_markup(car_id: int):
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🔄 Замінити фото", callback_data=CarCb(action="photoset", car_id=car_id))
    keyboard.button(text="🗑 Видалити фото", callback_data=CarCb(action="photodel", car_id=car_id))
    keyboard.button(text="⬅️ До авто", callback_data=CarCb(action="show", car_id=car_id))
    keyboard.adjust(2, 1)
    return keyboard.as_markup()


async def ask_for_photo(callback: CallbackQuery, state: FSMContext, car_id: int, title: str) -> None:
    await state.set_state(EditCarForm.waiting_photo)
    await state.update_data(car_id=car_id)
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="✖ Скасувати", callback_data=CarCb(action="show", car_id=car_id))
    await safe_edit(
        callback.message,
        f"📷 Фото авто · {title}\n\n"
        "Надішліть одне фото авто (як звичайне фото або файлом). Воно стане головним фото "
        "і на сайті. Геолокацію й інші службові дані з фото буде прибрано.",
        keyboard.as_markup(),
    )


@dp.callback_query(CarCb.filter(F.action.in_({"photo", "photoset"})))
async def car_photo_button(callback: CallbackQuery, callback_data: CarCb, state: FSMContext) -> None:
    """photo — показати фото (немає — попросити надіслати); photoset — замінити."""
    await state.clear()
    car_id = callback_data.car_id
    found = await ai_title(callback.from_user, car_id)
    if found is None:
        await callback.answer(NOT_FOUND_CAR, show_alert=True)
        return
    user_id, title = found

    photo = None
    if callback_data.action == "photo":
        async with db.session_factory() as session:
            photo = await services.get_car_photo(session, car_id, owner_id=user_id)
    if photo is None:
        await ask_for_photo(callback, state, car_id, title)
        await callback.answer()
        return

    await callback.message.answer_photo(
        BufferedInputFile(photo.content, filename=f"car-{car_id}.jpg"),
        caption=f"📷 {title}",
        reply_markup=photo_actions_markup(car_id),
    )
    await callback.answer()


@dp.message(EditCarForm.waiting_photo, F.photo | F.document)
async def car_photo_received(message: Message, state: FSMContext) -> None:
    car_id = (await state.get_data())["car_id"]
    if message.document and not (message.document.mime_type or "").startswith("image/"):
        await message.answer("Це не картинка. Надішліть фото авто (JPEG, PNG або WebP).")
        return
    file = message.photo[-1] if message.photo else message.document  # найбільший розмір фото
    if (file.file_size or 0) > photos.MAX_UPLOAD_BYTES:
        await message.answer("Фото завелике: максимум 15 МБ.")
        return

    buffer = io.BytesIO()
    await message.bot.download(file, destination=buffer)
    async with db.session_factory() as session:
        user = await get_db_user(session, message.from_user)
        try:
            saved = await services.set_car_photo(session, car_id, buffer.getvalue(), owner_id=user.id)
        except AppError as error:
            await message.answer(f"⚠️ {error.message}")
            return
        car = await crud.get_car(session, car_id)
        await session.commit()

    await state.clear()
    logger.info("Фото авто car_id=%s збережено з бота (%s КБ)", car_id, saved.size_bytes // 1024)
    await message.answer_photo(
        BufferedInputFile(saved.content, filename=f"car-{car_id}.jpg"),
        caption=f"✅ Фото збережено · {car_title(car)}\nТепер воно показується і на сайті.",
        reply_markup=back_to_car_markup(car_id),
    )


@dp.message(EditCarForm.waiting_photo, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_BUTTONS))
async def car_photo_expected(message: Message, state: FSMContext) -> None:
    car_id = (await state.get_data())["car_id"]
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="✖ Скасувати", callback_data=CarCb(action="show", car_id=car_id))
    await message.answer("Надішліть саме фото авто (не текст) або натисніть «Скасувати».", reply_markup=keyboard.as_markup())


@dp.callback_query(CarCb.filter(F.action == "photodel"))
async def car_photo_delete_button(callback: CallbackQuery, callback_data: CarCb, state: FSMContext) -> None:
    await state.clear()
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🗑 Так, видалити фото", callback_data=CarCb(action="photodelok", car_id=callback_data.car_id))
    keyboard.button(text="✖ Скасувати", callback_data=CarCb(action="photo", car_id=callback_data.car_id))
    keyboard.adjust(1)
    await safe_edit(
        callback.message,
        "🗑 Видалити фото авто?\nНа сайті знову показуватиметься загальне фото моделі з Вікіпедії.",
        keyboard.as_markup(),
    )
    await callback.answer()


@dp.callback_query(CarCb.filter(F.action == "photodelok"))
async def car_photo_delete_confirmed(callback: CallbackQuery, callback_data: CarCb) -> None:
    async with db.session_factory() as session:
        user = await get_db_user(session, callback.from_user)
        try:
            await services.delete_car_photo(session, callback_data.car_id, owner_id=user.id)
        except AppError as error:
            await callback.answer(error.message, show_alert=True)
            return
        await session.commit()
    logger.info("Фото авто car_id=%s видалено з бота", callback_data.car_id)
    await safe_edit(callback.message, "✅ Фото авто видалено.", back_to_car_markup(callback_data.car_id))
    await callback.answer("Видалено")


@dp.callback_query(CarCb.filter(F.action == "del"))
async def car_delete_button(callback: CallbackQuery, callback_data: CarCb, state: FSMContext) -> None:
    """Підтвердження видалення авто: показуємо, скільки операцій зникне разом з ним."""
    await state.clear()
    async with db.session_factory() as session:
        user = await get_db_user(session, callback.from_user)
        car = await crud.get_car(session, callback_data.car_id, owner_id=user.id)
        if car is None:
            await callback.answer(NOT_FOUND_CAR, show_alert=True)
            return
        summary = await crud.car_summary(session, car.id)
        count = await crud.count_car_transactions(session, car.id)
        await session.commit()

    lines = ["🗑 Видалити авто?", "", car_card(car, summary), ""]
    if count:
        what = "витрати й продаж" if summary.sold else "усі витрати по ньому"
        lines.append(f"⚠️ Разом з авто буде видалено {plural_uk(count, 'операцію', 'операції', 'операцій')} — {what}.")
        if summary.sold:
            lines.append("Прибуток по цьому авто теж зникне.")
    else:
        lines.append("Операцій по цьому авто немає.")
    lines.append("Авто зникне і з бота, і з сайту. Скасувати це неможливо.")

    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🗑 Так, видалити авто", callback_data=CarCb(action="delok", car_id=car.id))
    keyboard.button(text="✖ Скасувати", callback_data=CarCb(action="show", car_id=car.id))
    keyboard.adjust(1)
    await safe_edit(callback.message, "\n".join(lines), keyboard.as_markup())
    await callback.answer()


@dp.callback_query(CarCb.filter(F.action == "delok"))
async def car_delete_confirmed(callback: CallbackQuery, callback_data: CarCb) -> None:
    async with db.session_factory() as session:
        user = await get_db_user(session, callback.from_user)
        car = await crud.get_car(session, callback_data.car_id, owner_id=user.id)
        if car is None:
            await callback.answer(NOT_FOUND_CAR, show_alert=True)
            return
        title = car_title(car)
        try:
            removed = await services.delete_car(session, car.id, owner_id=user.id)
        except AppError as error:
            await callback.answer(error.message, show_alert=True)
            return
        await session.commit()

    logger.info(
        "Видалено авто car_id=%s разом з %s операціями від user_id=%s",
        callback_data.car_id, removed, callback.from_user.id,
    )
    text = f"✅ Авто {title} видалено"
    text += f" разом з {plural_uk(removed, 'операцією', 'операціями', 'операціями')}." if removed else "."
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="⬅️ Усі авто", callback_data=CarCb(action="list"))
    await safe_edit(callback.message, text, keyboard.as_markup())
    await callback.answer("Видалено")


# --- AI-аналіз (Gemini) ---
#
# Та сама спільна логіка, що й у web-адмінці (app/ai.py): цифри рахує backend у SQL,
# Gemini лише пояснює їх, відповідь перевіряється й зберігається. Аналіз авто спільний
# для бота й сайту; «усі авто» в боті — лише авто цього користувача.

RISK_ICON = {"high": "🔴 Високий", "medium": "🟡 Середній", "low": "🟢 Низький"}
TELEGRAM_LIMIT = 4000  # Telegram приймає до 4096 символів у повідомленні


def ai_money(m: ai.Money) -> str:
    return f"{format_money(Decimal(str(m.uah)))} грн (${format_money(Decimal(str(m.usd)))})"


def ai_text(a: ai.AnalysisView, title: str) -> str:
    """Аналіз для повідомлення бота: висновок, факти з бази, категорії, ризики, поради."""
    f = a.facts
    lines = [f"🤖 AI-аналіз · {title}", "", a.summary, ""]
    if f.break_even:
        lines.append(f"🎯 Мінімальна ціна продажу, щоб вийти в нуль: {ai_money(f.break_even)}")
    if f.profit:
        label = "Прибуток по проданих авто" if f.cars else ("Збиток" if f.profit.uah < 0 else "Прибуток")
        lines.append(f"{'📉' if f.profit.uah < 0 else '📈'} {label}: {ai_money(f.profit)}")
    if not f.has_purchase:
        which = f": {', '.join(f.cars_without_purchase)}" if f.cars_without_purchase else ""
        lines.append(f"⚠️ Не записано купівлю авто{which} — витрати й беззбитковість занижені.")

    if a.categories:
        lines += ["", "📊 Основні категорії витрат"]
        for c in a.categories:
            amount = f"{format_money(Decimal(str(c.uah)))} грн, {c.share}%"
            lines.append(f"{category_label(c.name)} — {amount}\n   {c.comment}")
    if a.risks:
        lines += ["", "⚠️ Ризики"]
        lines += [f"{RISK_ICON[r.level]}: {r.title}\n   {r.details}" for r in a.risks]
    if a.advice:
        lines += ["", "💡 Поради"]
        lines += [f"• {v.title}\n   {v.details}" for v in a.advice]

    created = a.created_at.astimezone(rules.KYIV_TZ)
    lines += ["", f"🕓 Аналіз від {created:%d.%m.%Y %H:%M} · модель {a.model}"]
    if a.stale:
        lines.append("❗ Операції змінилися після цього аналізу — натисніть «🔄 Оновити аналіз».")

    text = "\n".join(lines)
    return text if len(text) <= TELEGRAM_LIMIT else text[: TELEGRAM_LIMIT - 1] + "…"


def ai_markup(car_id: int | None, has_analysis: bool):
    """Кнопки під аналізом: чат з AI (зліва) і новий аналіз, нижче — назад."""
    keyboard = InlineKeyboardBuilder()
    run_text = "🔄 Оновити аналіз" if has_analysis else "▶️ Запустити аналіз"
    if car_id is None:
        keyboard.button(text="💬 Чат з AI", callback_data=CarCb(action="chatall"))
        keyboard.button(text=run_text, callback_data=CarCb(action="aiallrun"))
        keyboard.button(text="⬅️ Усі авто", callback_data=CarCb(action="list"))
    else:
        keyboard.button(text="💬 Чат з AI", callback_data=CarCb(action="chat", car_id=car_id))
        keyboard.button(text=run_text, callback_data=CarCb(action="airun", car_id=car_id))
        keyboard.button(text="⬅️ До авто", callback_data=CarCb(action="show", car_id=car_id))
    keyboard.adjust(2, 1)
    return keyboard.as_markup()


async def leave_form(state: FSMContext) -> None:
    """Скасувати незавершену форму. Чат з AI лишається: він відкривається якраз під аналізом."""
    if await state.get_state() != ChatForm.chatting.state:
        await state.clear()


async def ai_title(tg_user: TgUser, car_id: int | None) -> tuple[int, str] | None:
    """id користувача в базі й назва для заголовка. None — авто немає або воно чуже."""
    async with db.session_factory() as session:
        user = await get_db_user(session, tg_user)
        title = "усі ваші авто"
        if car_id is not None:
            car = await crud.get_car(session, car_id, owner_id=user.id)
            if car is None:
                return None
            title = car_title(car)
        await session.commit()
    return user.id, title


@dp.callback_query(CarCb.filter(F.action.in_({"ai", "aiall"})))
async def ai_show_button(callback: CallbackQuery, callback_data: CarCb, state: FSMContext) -> None:
    """Показати збережений аналіз — без запиту до Gemini."""
    await leave_form(state)
    car_id = callback_data.car_id if callback_data.action == "ai" else None
    found = await ai_title(callback.from_user, car_id)
    if found is None:
        await callback.answer(NOT_FOUND_CAR, show_alert=True)
        return
    user_id, title = found
    try:
        analysis = await ai.latest(car_id=car_id, owner_id=user_id)
    except AppError as error:
        await callback.answer(error.message, show_alert=True)
        return

    if analysis is None:
        what = "цього авто" if car_id else "усіх ваших авто"
        text = (
            f"🤖 AI-аналіз · {title}\n\n"
            f"Аналізу {what} ще не було. Gemini підсумує витрати, знайде ризики й дасть поради.\n\n"
            "Марка, модель, суми й описи операцій надсилаються в Google Gemini; VIN та імена — ні."
        )
    else:
        text = ai_text(analysis, title)
    await safe_edit(callback.message, text, ai_markup(car_id, analysis is not None))
    await callback.answer()


@dp.callback_query(CarCb.filter(F.action.in_({"airun", "aiallrun"})))
async def ai_run_button(callback: CallbackQuery, callback_data: CarCb, state: FSMContext) -> None:
    """Новий аналіз: «Аналізую…» → запит до Gemini (до хвилини) → результат."""
    await leave_form(state)
    car_id = callback_data.car_id if callback_data.action == "airun" else None
    found = await ai_title(callback.from_user, car_id)
    if found is None:
        await callback.answer(NOT_FOUND_CAR, show_alert=True)
        return
    user_id, title = found

    # Відповідаємо на натискання одразу: інакше кнопка «крутиться», поки працює Gemini
    await callback.answer("Аналізую…")
    await safe_edit(callback.message, f"🤖 AI-аналіз · {title}\n\n⏳ Gemini аналізує операції. Це може тривати до хвилини…")
    try:
        analysis = await ai.analyze(car_id=car_id, owner_id=user_id)
    except AppError as error:
        logger.warning("AI-аналіз у боті не вдався: %s", type(error).__name__)
        keyboard = InlineKeyboardBuilder()
        retry = CarCb(action="aiallrun") if car_id is None else CarCb(action="airun", car_id=car_id)
        back = CarCb(action="list") if car_id is None else CarCb(action="show", car_id=car_id)
        keyboard.button(text="🔄 Спробувати ще раз", callback_data=retry)
        keyboard.button(text="⬅️ Назад", callback_data=back)
        keyboard.adjust(1)
        await safe_edit(callback.message, f"🤖 AI-аналіз · {title}\n\n⚠️ {error.message}", keyboard.as_markup())
        return

    logger.info("AI-аналіз у боті id=%s від user_id=%s", analysis.id, callback.from_user.id)
    text = ai_text(analysis, title)
    if analysis.reused:
        # Дані ті самі — backend повернув збережений аналіз, а не робив новий запит до AI
        text = "ℹ️ Операції не змінилися з останнього аналізу — показано збережений, без нового запиту до AI.\n\n" + text
    await safe_edit(callback.message, text, ai_markup(car_id, True))


# --- Чат з AI (Gemini + LangGraph) ---
#
# Та сама спільна логіка, що й на сайті (app/chat.py): пам'ять розмови за thread_id, tools читають,
# а змінити AI може лише через пропозицію — картку з кнопками «✅ Підтвердити» / «❌ Скасувати»
# (app/ai_actions.py). У боті — лише авто цього користувача. Поки чат відкритий, кожне текстове
# повідомлення — питання до AI; кнопки меню й команди працюють як завжди (і закривають чат).


class ChatForm(StatesGroup):
    """Розмова з AI. У даних стану: chat_thread (thread_id), chat_car_id, chat_title."""

    chatting = State()


CHAT_EXAMPLES = {
    "car": (
        "• Які найбільші витрати?\n• Скільки витрачено за категоріями?\n• Які є ризики?\n"
        "• Додай витрату 1500 грн на мийку"
    ),
    "all": (
        "• Проаналізуй витрати за цей місяць\n• Яке авто обійшлося найдорожче?\n• А тепер покажи тільки ризики\n"
        "• Зміни суму останнього ремонту BMW на 2000 грн"
    ),
}
CHAT_CLOSED = f"Чат уже завершено. Відкрийте його знову: {BTN_CARS} → авто → «💬 Чат з AI»."


def chat_markup():
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🆕 Нова розмова", callback_data=CarCb(action="chatnew"))
    keyboard.button(text="✖️ Завершити чат", callback_data=CarCb(action="chatend"))
    keyboard.adjust(2)
    return keyboard.as_markup()


async def db_user_id(tg_user: TgUser) -> int:
    async with db.session_factory() as session:
        user = await get_db_user(session, tg_user)
        await session.commit()
    return user.id


@dp.callback_query(CarCb.filter(F.action.in_({"chat", "chatall"})))
async def chat_start_button(callback: CallbackQuery, callback_data: CarCb, state: FSMContext) -> None:
    """Відкрити чат під аналізом — окремим повідомленням з підказками."""
    car_id = callback_data.car_id if callback_data.action == "chat" else None
    found = await ai_title(callback.from_user, car_id)
    if found is None:
        await callback.answer(NOT_FOUND_CAR, show_alert=True)
        return
    user_id, title = found
    if await state.get_state() == ChatForm.chatting.state:
        # Попередня розмова більше не потрібна — звільняємо пам'ять
        await chat.forget((await state.get_data()).get("chat_thread"), owner_id=user_id)
    await state.set_state(ChatForm.chatting)
    await state.set_data({"chat_car_id": car_id, "chat_title": title, "chat_thread": None})
    await callback.message.answer(
        f"💬 Чат з AI · {title}\n\n"
        f"Пишіть питання звичайним повідомленням, наприклад:\n{CHAT_EXAMPLES['all' if car_id is None else 'car']}\n\n"
        "Я пам'ятаю попередні питання цієї розмови. Можу запропонувати нову витрату чи зміну витрати — "
        "запишу її лише після вашого «✅ Підтвердити». Видалити витрату — теж лише після вашого "
        "«🗑 Видалити». Продаж і авто не чіпаю. "
        "Назви авто, суми, категорії й описи операцій надсилаються в Google Gemini; VIN та імена — ні.",
        reply_markup=chat_markup(),
    )
    await callback.answer()


@dp.message(ChatForm.chatting, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_BUTTONS))
async def chat_message(message: Message, state: FSMContext) -> None:
    """Питання до AI: «⏳ Думаю…» → відповідь (зазвичай кілька секунд, у гірших випадках до хвилини)."""
    data = await state.get_data()
    user_id = await db_user_id(message.from_user)
    pending = await message.answer("⏳ Думаю…")
    try:
        reply = await chat.ask(
            message.text,
            data.get("chat_thread"),
            car_id=data.get("chat_car_id"),
            owner_id=user_id,
            client=f"tg:{message.from_user.id}",
        )
    except AppError as error:
        await safe_edit(pending, f"⚠️ {error.message}", chat_markup())
        return
    except Exception:
        logger.exception("AI-чат у боті: несподівана помилка")
        await safe_edit(pending, "⚠️ Не вдалося отримати відповідь. Спробуйте ще раз.", chat_markup())
        return

    # Поки AI відповідав, чат могли закрити чи почати нову розмову — тоді thread_id не зберігаємо
    now = await state.get_data()
    still_same = await state.get_state() == ChatForm.chatting.state and all(
        now.get(key) == data.get(key) for key in ("chat_thread", "chat_car_id")
    )
    if still_same:
        await state.update_data(chat_thread=reply.thread_id)
    if reply.actions:
        await show_actions(message, pending, reply.actions, state, now, save=still_same)
        return
    text = reply.answer
    if reply.new_thread and data.get("chat_thread"):
        text = "ℹ️ Попередню розмову забуто (бот перезапускався) — почали нову.\n\n" + text
    await safe_edit(pending, text, chat_markup())


# --- Дія, запропонована AI: людина підтверджує → backend виконує ---

ACTION_STATUS = {
    ai_actions.CONFIRMED: "✅ Підтверджено",
    ai_actions.CANCELLED: "❌ Скасовано — нічого не записано",
    ai_actions.FAILED: "⚠️ Не виконано",
    ai_actions.EXPIRED: "⌛ Час на підтвердження минув — нічого не записано",
}


def is_delete(view: ai_actions.ActionView) -> bool:
    return view.action_type == ai_actions.DELETE_TRANSACTION


def action_card_text(view: ai_actions.ActionView, status_line: str | None = None) -> str:
    """Картка дії: що саме буде записано чи видалено. Внизу — статус (після рішення) або підказка."""
    header = "🗑 Запропоновано видалення" if is_delete(view) else "📝 Запропонована дія"
    text = f"{header}\n\n{ai_actions.card_text(view)}\n\n"
    if status_line is not None:
        return text + status_line
    minutes = int(ai_actions.ACTION_TTL.total_seconds() // 60)
    if is_delete(view):
        return text + (
            "Нічого ще не видалено. Видалення не можна відкотити — перевірте дані "
            f"й натисніть «🗑 Видалити» протягом {minutes} хв."
        )
    return text + (
        f"Нічого ще не записано. Перевірте дані й підтвердіть протягом {minutes} хв.\n"
        "Щоб виправити — напишіть у чат, наприклад «ні, 100 $» чи «дата 05.12»: "
        "AI підготує нову картку замість цієї."
    )


def card_head(card: str) -> str:
    """Картка без нижнього абзацу (підказки чи статусу) — щоб дописати новий статус."""
    return card.rsplit("\n\n", 1)[0]


def decision_status(view: ai_actions.ActionView) -> tuple[str, int | None]:
    """Рядок статусу після рішення і номер створеної/зміненої операції (для «Відкрити операцію»)."""
    status = ACTION_STATUS.get(view.status, view.status)
    if view.status == ai_actions.CONFIRMED:
        # Видалену операцію відкрити вже не можна
        return f"{status} — {view.result}.", None if is_delete(view) else view.transaction_id
    if view.status == ai_actions.FAILED:
        return f"{status}: {view.error}", None
    return status, None


def action_markup(
    action_id: int | None = None, tx_id: int | None = None, with_chat: bool = True, delete: bool = False
):
    """Кнопки картки дії: рішення (поки чернетка чекає) або «Відкрити операцію» (після підтвердження),
    а під ними — кнопки чату, щоб розмову можна було продовжити з цього ж повідомлення."""
    keyboard = InlineKeyboardBuilder()
    rows = []
    if action_id is not None:
        keyboard.button(
            text="🗑 Видалити" if delete else "✅ Підтвердити", callback_data=ActCb(action="ok", action_id=action_id)
        )
        keyboard.button(
            text="❌ Не видаляти" if delete else "❌ Скасувати", callback_data=ActCb(action="no", action_id=action_id)
        )
        rows.append(2)
    if tx_id is not None:
        keyboard.button(text="📄 Відкрити операцію", callback_data=TxCb(action="show", tx_id=tx_id))
        rows.append(1)
    if with_chat:
        keyboard.button(text="🆕 Нова розмова", callback_data=CarCb(action="chatnew"))
        keyboard.button(text="✖️ Завершити чат", callback_data=CarCb(action="chatend"))
        rows.append(2)
    keyboard.adjust(*rows)
    return keyboard.as_markup() if rows else None


def all_markup(count: int):
    """Під кількома картками: вирішити всі разом (кожна дія однаково виконується й записується окремо)."""
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text=f"✅ Підтвердити всі ({count})", callback_data=ActCb(action="all", action_id=0))
    keyboard.button(text="❌ Скасувати всі", callback_data=ActCb(action="none", action_id=0))
    keyboard.button(text="🆕 Нова розмова", callback_data=CarCb(action="chatnew"))
    keyboard.button(text="✖️ Завершити чат", callback_data=CarCb(action="chatend"))
    keyboard.adjust(2, 2)
    return keyboard.as_markup()


async def edit_by_id(bot: Bot, chat_id: int, message_id: int, text: str, markup=None) -> None:
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id, reply_markup=markup)
    except TelegramBadRequest:
        pass  # повідомлення вже змінено чи видалено — не страшно


async def show_actions(
    message: Message, pending: Message, actions: list, state: FSMContext, data: dict, save: bool
) -> None:
    """AI запропонував дії: картки з точними даними з backend (текст AI переказував би те саме).

    Одна дія — одна картка з кнопками. Кілька (витрата на кожне авто) — картка на кожну і внизу
    «Підтвердити всі» / «Скасувати всі». Без «✅ Підтвердити» нічого не записано.
    Видалення в «Підтвердити всі» не входять: кожне — лише кнопкою «🗑 Видалити» на своїй картці.
    Картки попередньої пропозиції backend уже скасував — позначаємо їх «Замінено».
    """
    for old in (data.get("chat_cards") or {}).values():
        await edit_by_id(message.bot, message.chat.id, old["msg"], f"{old['head']}\n\n{REPLACED}")
    if data.get("chat_cards_all"):
        await edit_by_id(message.bot, message.chat.id, data["chat_cards_all"], REPLACED)

    cards, all_msg = {}, None
    if len(actions) == 1:
        view = actions[0]
        card = action_card_text(view)
        await safe_edit(pending, card, action_markup(view.action_id, delete=is_delete(view)))
        cards[str(view.action_id)] = {"msg": pending.message_id, "head": card_head(card), "delete": is_delete(view)}
    else:
        await safe_edit(pending, f"📝 AI пропонує кілька дій ({len(actions)}) — по картці на кожну. Перевірте їх:")
        for view in actions:
            card = action_card_text(view)
            sent = await message.answer(
                card, reply_markup=action_markup(view.action_id, with_chat=False, delete=is_delete(view))
            )
            cards[str(view.action_id)] = {"msg": sent.message_id, "head": card_head(card), "delete": is_delete(view)}
        batch = sum(1 for view in actions if not is_delete(view))
        deletes = len(actions) - batch
        if batch >= 2:
            text = (
                f"Нічого ще не записано. Підтвердьте кожну картку окремо або всі {batch} разом "
                "(кожна операція однаково перевіряється й записується окремо)."
            )
            if deletes:
                text += f" Видалення ({deletes}) — лише окремо, кнопкою «🗑 Видалити» на картці."
            summary = await message.answer(text, reply_markup=all_markup(batch))
        else:
            summary = await message.answer(
                "Нічого ще не виконано. Видалення підтверджуються лише по одному — натисніть «🗑 Видалити» "
                "на кожній картці, яку справді треба видалити.",
                reply_markup=chat_markup(),
            )
        all_msg = summary.message_id
    if save:
        await state.update_data(chat_cards=cards, chat_cards_all=all_msg)


REPLACED = "🔁 Замінено новою пропозицією — нічого не записано."


@dp.callback_query(ActCb.filter(F.action.in_({"ok", "no"})))
async def action_decision_button(callback: CallbackQuery, callback_data: ActCb, state: FSMContext) -> None:
    """«✅ Підтвердити» / «❌ Скасувати» під карткою дії. Працює й після завершення чату (поки не минув строк)."""
    confirm = callback_data.action == "ok"
    head = card_head(callback.message.text or "")
    data = await state.get_data()
    cards = dict(data.get("chat_cards") or {})
    single = len(cards) <= 1  # одна картка — з кнопками чату; кілька — кнопки чату внизу
    # Рішення по цій картці прийнято — наступна пропозиція її вже не «замінює»
    card = cards.pop(str(callback_data.action_id), None)
    delete = bool(card and card.get("delete")) or callback.message.text.startswith("🗑")
    if card is not None:
        await state.update_data(chat_cards=cards)
        if data.get("chat_cards_all") and not any(not c.get("delete") for c in cards.values()):
            # Звичайних карток не лишилось — кнопки «всі» більше не потрібні
            note = "Усі пропозиції вирішено." if not cards else "Лишились видалення — кожне підтвердьте на картці."
            await edit_by_id(callback.bot, callback.message.chat.id, data["chat_cards_all"], note, chat_markup())
            await state.update_data(chat_cards_all=None)
    # Кнопки прибираємо одразу — друге натискання під час виконання неможливе
    doing = ("Видаляю…" if delete else "Записую…") if confirm else "Скасовую…"
    await safe_edit(callback.message, f"{head}\n\n⏳ {doing}")
    await callback.answer()
    try:
        view = await chat.decide_action(
            callback_data.action_id,
            confirm,
            owner_id=await db_user_id(callback.from_user),
            client=f"tg:{callback.from_user.id}",
        )
    except AppError as error:  # уже підтверджено / скасовано / застаріла / чужа
        await safe_edit(callback.message, f"{head}\n\n⚠️ {error.message}", action_markup(with_chat=single))
        return
    except Exception:
        logger.exception("Дія AI у боті: несподівана помилка")
        await safe_edit(
            callback.message, f"{head}\n\n⚠️ Не вдалося виконати. Спробуйте ще раз.",
            action_markup(callback_data.action_id, with_chat=single, delete=delete),
        )
        return

    status, tx_id = decision_status(view)
    await safe_edit(callback.message, action_card_text(view, status), action_markup(tx_id=tx_id, with_chat=single))


@dp.callback_query(ActCb.filter(F.action.in_({"all", "none"})))
async def action_all_button(callback: CallbackQuery, callback_data: ActCb, state: FSMContext) -> None:
    """«Підтвердити всі» / «Скасувати всі»: те саме, що натиснути кнопку на кожній картці по черзі.
    Кожна дія перевіряється й записується окремо: одна не вдалася — інші однаково виконуються.
    Видалення сюди не входять — їх людина підтверджує лише окремо на картці."""
    confirm = callback_data.action == "all"
    data = await state.get_data()
    all_cards = data.get("chat_cards") or {}
    cards = {key: card for key, card in all_cards.items() if not card.get("delete")}
    deletes = {key: card for key, card in all_cards.items() if card.get("delete")}
    if not cards or data.get("chat_cards_all") != callback.message.message_id:
        await callback.answer("Ці пропозиції вже вирішено або замінено.", show_alert=True)
        await safe_edit(callback.message, "Ці пропозиції вже вирішено або замінено.", chat_markup())
        return
    await state.update_data(chat_cards=deletes, chat_cards_all=None)
    await safe_edit(callback.message, f"⏳ {'Записую' if confirm else 'Скасовую'} {len(cards)}…")
    await callback.answer()

    owner_id = await db_user_id(callback.from_user)
    done = 0
    for key, card in cards.items():
        await edit_by_id(callback.bot, callback.message.chat.id, card["msg"], f"{card['head']}\n\n⏳ …")
        try:
            view = await chat.decide_action(int(key), confirm, owner_id=owner_id, client=f"tg:{callback.from_user.id}")
            status, tx_id = decision_status(view)
            text, markup = action_card_text(view, status), action_markup(tx_id=tx_id, with_chat=False)
            done += view.status in (ai_actions.CONFIRMED, ai_actions.CANCELLED)
        except AppError as error:
            text, markup = f"{card['head']}\n\n⚠️ {error.message}", None
        except Exception:
            logger.exception("Дія AI у боті: несподівана помилка")
            text, markup = f"{card['head']}\n\n⚠️ Не вдалося виконати.", None
        await edit_by_id(callback.bot, callback.message.chat.id, card["msg"], text, markup)

    total = len(cards)
    if confirm:
        summary = f"✅ Підтверджено {done} з {total}." + ("" if done == total else " Причини — на картках вище.")
    else:
        summary = f"❌ Скасовано {done} з {total} — нічого не записано."
    if deletes:
        summary += f" Видалення ({len(deletes)}) — окремо на картках."
    await safe_edit(callback.message, summary, chat_markup())


@dp.message(ChatForm.chatting, ~F.text)
async def chat_not_text(message: Message) -> None:
    await message.answer("💬 Напишіть питання текстом. Завершити чат — «✖️ Завершити чат» або /cancel.")


@dp.callback_query(CarCb.filter(F.action == "chatnew"))
async def chat_new_button(callback: CallbackQuery, state: FSMContext) -> None:
    if await state.get_state() != ChatForm.chatting.state:
        await callback.answer(CHAT_CLOSED, show_alert=True)
        return
    data = await state.get_data()
    await chat.forget(data.get("chat_thread"), owner_id=await db_user_id(callback.from_user))
    await state.update_data(chat_thread=None, chat_cards=None, chat_cards_all=None)
    await callback.message.answer(
        f"🆕 Нова розмова · {data.get('chat_title')}\n\nПопередні питання я вже не пам'ятаю — пишіть нове питання.",
        reply_markup=chat_markup(),
    )
    await callback.answer()


@dp.callback_query(CarCb.filter(F.action == "chatend"))
async def chat_end_button(callback: CallbackQuery, state: FSMContext) -> None:
    if await state.get_state() == ChatForm.chatting.state:
        data = await state.get_data()
        await chat.forget(data.get("chat_thread"), owner_id=await db_user_id(callback.from_user))
        await state.clear()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass  # кнопки вже прибрано або повідомлення застаре — не страшно
    await callback.message.answer(f"✖️ Чат з AI завершено. Відкрити знову — {BTN_CARS} → авто → «💬 Чат з AI».")
    await callback.answer()


# --- Операція: перегляд і меню змін ---


@dp.callback_query(TxCb.filter(F.action.in_({"show", "edit", "cancel"})))
async def tx_show_button(callback: CallbackQuery, callback_data: TxCb, state: FSMContext) -> None:
    """show — картка з діями; edit / cancel — меню «що змінити» (cancel — скасувати введення тексту)."""
    await state.clear()
    view = await tx_view(callback.from_user, callback_data.tx_id, edit_menu=callback_data.action != "show")
    if view is None:
        await callback.answer(NOT_FOUND_TX, show_alert=True)
        return
    await safe_edit(callback.message, *view)
    await callback.answer()


@dp.callback_query(TxCb.filter(F.action == "field"))
async def tx_field_button(callback: CallbackQuery, callback_data: TxCb, state: FSMContext) -> None:
    """Вибрано поле для зміни — показуємо варіанти або просимо надіслати нове значення."""
    tx_id, field = callback_data.tx_id, callback_data.value
    async with db.session_factory() as session:
        loaded = await load_tx(session, callback.from_user, tx_id)
        if loaded is None:
            await callback.answer(NOT_FOUND_TX, show_alert=True)
            return
        user, t, category, car = loaded
        categories = await crud.list_categories(session, EXPENSE) if field == "category" else []
        other_cars = []
        if field == "car":
            for other in await crud.list_cars(session, user.id):
                # Продаж можна перенести лише на непродане авто
                if other.id != t.car_id and not (
                    category.type == INCOME and await crud.car_is_sold(session, other.id)
                ):
                    other_cars.append(other)
        await session.commit()

    card = tx_card(t, category, car)
    back = TxCb(action="edit", tx_id=tx_id)
    keyboard = InlineKeyboardBuilder()

    if field == "date":
        keyboard.button(text="📅 Сьогодні", callback_data=TxCb(action="date", tx_id=tx_id, value="today"))
        keyboard.button(text="📅 Вчора", callback_data=TxCb(action="date", tx_id=tx_id, value="yesterday"))
        keyboard.button(text="✏️ Інша дата", callback_data=TxCb(action="date", tx_id=tx_id, value="other"))
        keyboard.button(text="⬅️ Назад", callback_data=back)
        keyboard.adjust(2, 1, 1)
        prompt = "📅 Нова дата операції (курс НБУ буде взято на нову дату):"
    elif field == "amount":
        await state.set_state(EditTxForm.entering_amount)
        await state.update_data(tx_id=tx_id)
        await safe_edit(
            callback.message,
            f"{card}\n\n💵 Надішліть нову суму {CURRENCY_IN[t.currency]} — лише число, "
            "наприклад 450 або 1250,50",
            cancel_edit_markup(tx_id),
        )
        await callback.answer()
        return
    elif field == "currency":
        for code, text in CURRENCY_BUTTONS.items():
            mark = " ✓" if code == t.currency else ""
            keyboard.button(text=text + mark, callback_data=TxCb(action="cur", tx_id=tx_id, value=code))
        keyboard.button(text="⬅️ Назад", callback_data=back)
        keyboard.adjust(2, 1)
        prompt = (
            f"💱 У якій валюті сума {format_money(t.amount)}? Число лишається, змінюється лише валюта — "
            "друга валюта перерахується за курсом НБУ."
        )
    elif field == "category" and category.type == EXPENSE:
        for c in categories:
            mark = " ✓" if c.id == t.category_id else ""
            keyboard.button(text=category_label(c.name) + mark, callback_data=TxCb(action="cat", tx_id=tx_id, value=str(c.id)))
        keyboard.button(text="⬅️ Назад", callback_data=back)
        keyboard.adjust(*rows(*[2] * (len(categories) // 2), len(categories) % 2, 1))
        prompt = "🏷 Нова категорія:"
    elif field == "description":
        await state.set_state(EditTxForm.entering_description)
        await state.update_data(tx_id=tx_id)
        await safe_edit(
            callback.message,
            f"{card}\n\n📝 Надішліть новий опис. Щоб прибрати опис — надішліть «-».",
            cancel_edit_markup(tx_id),
        )
        await callback.answer()
        return
    elif field == "car":
        if not other_cars:
            note = "непроданого авто" if category.type == INCOME else "авто"
            await callback.answer(f"Немає іншого {note}, на яке можна перенести операцію.", show_alert=True)
            return
        for other in other_cars:
            keyboard.button(text=f"🚗 {car_title(other)}", callback_data=TxCb(action="car", tx_id=tx_id, value=str(other.id)))
        keyboard.button(text="⬅️ Назад", callback_data=back)
        keyboard.adjust(1)
        prompt = "🚗 На яке авто перенести операцію?"
    else:
        await callback.answer("Це поле змінити не можна.", show_alert=True)
        return

    await safe_edit(callback.message, f"{card}\n\n{prompt}", keyboard.as_markup())
    await callback.answer()


# --- Зміна з кнопок: дата, валюта, категорія, авто ---


@dp.callback_query(TxCb.filter(F.action == "date"))
async def tx_date_button(callback: CallbackQuery, callback_data: TxCb, state: FSMContext) -> None:
    tx_id = callback_data.tx_id
    if callback_data.value == "other":
        await state.set_state(EditTxForm.entering_date)
        await state.update_data(tx_id=tx_id)
        await safe_edit(callback.message, f"✏️ Нова дата операції.\n\n{DATE_HELP}", cancel_edit_markup(tx_id))
        await callback.answer()
        return
    day = kyiv_today() if callback_data.value == "today" else kyiv_today() - timedelta(days=1)
    await save_and_show(callback, tx_id, operation_date=day)


@dp.callback_query(TxCb.filter(F.action == "cur"))
async def tx_currency_button(callback: CallbackQuery, callback_data: TxCb) -> None:
    await save_and_show(callback, callback_data.tx_id, currency=callback_data.value)


@dp.callback_query(TxCb.filter(F.action == "cat"))
async def tx_category_button(callback: CallbackQuery, callback_data: TxCb) -> None:
    await save_and_show(callback, callback_data.tx_id, category_id=int(callback_data.value))


@dp.callback_query(TxCb.filter(F.action == "car"))
async def tx_car_button(callback: CallbackQuery, callback_data: TxCb) -> None:
    await save_and_show(callback, callback_data.tx_id, car_id=int(callback_data.value))


# --- Зміна з тексту: дата, сума, опис ---

# Текст із кнопок меню чи команда — не нове значення: їх обробляють інші обробники
EDIT_TEXT = (F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_BUTTONS))


@dp.message(EditTxForm.entering_date, *EDIT_TEXT)
async def tx_enter_date(message: Message, state: FSMContext) -> None:
    tx_id = (await state.get_data())["tx_id"]
    parsed = parse_date(message.text)
    if isinstance(parsed, str):
        await message.answer(parsed, reply_markup=cancel_edit_markup(tx_id))
        return
    error = await update_tx(message.from_user, tx_id, operation_date=parsed)
    if error:
        await message.answer(f"⚠️ {error}", reply_markup=cancel_edit_markup(tx_id))
        return
    await state.clear()
    await answer_saved(message, tx_id, "operation_date")


@dp.message(EditTxForm.entering_amount, *EDIT_TEXT)
async def tx_enter_amount(message: Message, state: FSMContext) -> None:
    tx_id = (await state.get_data())["tx_id"]
    text = message.text.strip()
    if not AMOUNT_RE.match(text):
        await message.answer(
            "Напишіть лише число, без пробілів: 450 або 1250,50", reply_markup=cancel_edit_markup(tx_id)
        )
        return
    try:
        amount = rules.check_amount(Decimal(text.replace(",", ".")))
    except ValidationError as error:
        await message.answer(error.message, reply_markup=cancel_edit_markup(tx_id))
        return
    error = await update_tx(message.from_user, tx_id, amount=amount)
    if error:
        await message.answer(f"⚠️ {error}", reply_markup=cancel_edit_markup(tx_id))
        return
    await state.clear()
    await answer_saved(message, tx_id, "amount")


@dp.message(EditTxForm.entering_description, *EDIT_TEXT)
async def tx_enter_description(message: Message, state: FSMContext) -> None:
    tx_id = (await state.get_data())["tx_id"]
    text = message.text.strip()
    try:
        description = None if text == "-" else rules.check_description(text)
    except ValidationError as error:
        await message.answer(error.message, reply_markup=cancel_edit_markup(tx_id))
        return
    error = await update_tx(message.from_user, tx_id, description=description)
    if error:
        await message.answer(f"⚠️ {error}", reply_markup=cancel_edit_markup(tx_id))
        return
    await state.clear()
    await answer_saved(message, tx_id, "description")


# --- Видалення з підтвердженням ---


@dp.callback_query(TxCb.filter(F.action == "del"))
async def tx_delete_button(callback: CallbackQuery, callback_data: TxCb, state: FSMContext) -> None:
    await state.clear()
    async with db.session_factory() as session:
        loaded = await load_tx(session, callback.from_user, callback_data.tx_id)
        await session.commit()
    if loaded is None:
        await callback.answer(NOT_FOUND_TX, show_alert=True)
        return
    _, t, category, car = loaded

    lines = ["🗑 Видалити операцію?", "", tx_card(t, category, car), ""]
    if category.type == INCOME:
        lines.append("⚠️ Це продаж. Після видалення авто стане непроданим, а прибуток зникне.")
    lines.append("Операцію буде видалено з бази назавжди.")
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🗑 Так, видалити", callback_data=TxCb(action="delok", tx_id=t.id))
    keyboard.button(text="✖ Скасувати", callback_data=TxCb(action="show", tx_id=t.id))
    keyboard.adjust(2)
    await safe_edit(callback.message, "\n".join(lines), keyboard.as_markup())
    await callback.answer()


@dp.callback_query(TxCb.filter(F.action == "delok"))
async def tx_delete_confirmed(callback: CallbackQuery, callback_data: TxCb) -> None:
    async with db.session_factory() as session:
        loaded = await load_tx(session, callback.from_user, callback_data.tx_id)
        if loaded is None:
            await callback.answer(NOT_FOUND_TX, show_alert=True)
            return
        user, t, category, car = loaded
        try:
            await services.delete_transaction(session, t.id, owner_id=user.id)
        except AppError as error:
            await callback.answer(error.message, show_alert=True)
            return
        summary = await crud.car_summary(session, car.id)
        await session.commit()

    logger.info("Видалено операцію transaction_id=%s від user_id=%s", t.id, callback.from_user.id)
    done = "✅ Продаж видалено — авто знову в роботі." if category.type == INCOME else "✅ Операцію видалено."
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="📄 До операцій авто", callback_data=CarCb(action="ops", car_id=car.id))
    keyboard.button(text="⬅️ Усі авто", callback_data=CarCb(action="list"))
    keyboard.adjust(1)
    await safe_edit(
        callback.message, f"{done}\n\n📊 Підсумок по авто\n{car_card(car, summary)}", keyboard.as_markup()
    )
    await callback.answer("Видалено")


@dp.callback_query()
async def outdated_button(callback: CallbackQuery) -> None:
    """Кнопка, яку не впізнав жоден обробник: наприклад, зі старого повідомлення після оновлення бота."""
    await callback.answer("Ця кнопка вже не діє. Відкрийте «📋 Мої авто» ще раз.", show_alert=True)


@dp.message()
async def unknown_message(message: Message) -> None:
    """Усе, що не підійшло жодному обробнику вище: бот не мовчить, а підказує."""
    await message.answer(
        f"🤔 Не зрозумів повідомлення.\n\n{COMMANDS_TEXT}\n\n"
        f"Питання до AI — у чаті: {BTN_CARS} → авто → «💬 Чат з AI».",
        reply_markup=main_menu(),
    )


async def main() -> None:
    token = os.getenv("BOT_TOKEN")
    if not token:
        logger.error("Не задано BOT_TOKEN — бот не може запуститися")
        raise SystemExit("Не задано BOT_TOKEN. Додайте його у файл .env (див. .env.example).")

    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        logger.error("Не задано DATABASE_URL — бот не може підключитися до бази")
        raise SystemExit("Не задано DATABASE_URL. Додайте його у файл .env (див. .env.example).")

    db.setup_engine(database_url)
    await db.check_db()

    bot = Bot(token=token)
    # Якщо бот уже працює на Render (webhook), не заважаємо йому: polling з тим самим токеном
    # конфліктує з webhook. Повернути бота на ПК: python -m app.telegram_webhook off
    webhook = await bot.get_webhook_info()
    if webhook.url:
        logger.warning(
            "Бот уже працює на сервері через webhook (%s) — локальний бот не запускається. "
            "Щоб повернути бота на ПК: docker compose run --rm bot python -m app.telegram_webhook off",
            webhook.url,
        )
        await bot.session.close()
        await db.close_db()
        return
    # Список команд для кнопки «Меню» біля поля вводу в Telegram
    await bot.set_my_commands(BOT_COMMANDS)
    logger.info("Бот запускається")
    try:
        await dp.start_polling(bot)
    finally:
        await db.close_db()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    asyncio.run(main())
