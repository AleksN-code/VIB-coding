"""Backend API для web-адмінки.

Показує фінансові операції з Neon і змінює їх. React звертається тільки сюди,
до бази напряму не підключається: DATABASE_URL знає лише backend.

Будь-яка зміна проходить ланцюг:
    React-форма → цей API → перевірка (app/rules.py, app/services.py) → SQLAlchemy → Neon
Ту саму перевірку й логіку використовує Telegram-бот.

Доступ — лише після входу (api/auth.py): через Telegram-бота (кожен користувач) або паролем
ADMIN_PASSWORD (запасний вхід адміністратора). Без сесії кожен /api/... (крім PUBLIC_PATHS)
відповідає 401. Користувач бачить і змінює лише свої дані (owner_id у спільній логіці — як у боті),
адміністратор (ADMIN_TELEGRAM_IDS або пароль) — усе. Чуже авто чи операція — 404, як неіснуючі.
API доступний лише на цьому ПК (127.0.0.1).

Документація й перевірка в браузері: http://localhost:8000/docs
"""

import asyncio
import logging
import os
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Path, Query, Request, Response, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, PlainSerializer
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api import auth
from api.car_images import find_car_image
from app import ai, ai_actions, chat, db, photos, services, telegram_webhook, web_login
from app.errors import (
    AiBadResponseError,
    AiBusyError,
    AiQuotaError,
    AiUnavailableError,
    AppError,
    ConflictError,
    NotFoundError,
    RateLimitError,
    RateUnavailableError,
    ValidationError,
)
from app.models import EXPENSE, INCOME, Car, CarPhoto, Category, Transaction, User

load_dotenv()

# APP_ENV=production — сайт працює в інтернеті через HTTPS (Render):
# cookie лише через HTTPS, адреса відвідувача — із заголовків проксі, без /docs.
# Локально змінна не задана — усе як раніше.
PRODUCTION = os.getenv("APP_ENV", "").strip().lower() == "production"

# Записи API (хто що створив, змінив, видалив) — у логи контейнера: docker compose logs api
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
logger = logging.getLogger("api")

# Гроші в JSON — числами (1149000.0), а не рядками, щоб frontend одразу міг їх показати.
# У базі вони точні (numeric), округлення до цілого — на боці frontend.
Money = Annotated[Decimal, PlainSerializer(float, return_type=float, when_used="json")]


@asynccontextmanager
async def lifespan(app: FastAPI):
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("Не задано DATABASE_URL. Додайте його у файл .env (див. .env.example).")
    db.setup_engine(database_url)
    await db.check_db()
    # Пароль і адміністратори — лише з .env; без пароля вхід закрито для всіх
    auth.configure(
        os.getenv("ADMIN_PASSWORD"),
        os.getenv("ADMIN_TELEGRAM_IDS"),
        min_length=auth.PRODUCTION_MIN_PASSWORD_LENGTH if PRODUCTION else auth.MIN_PASSWORD_LENGTH,
    )
    # На хостингу бот працює в цьому ж процесі: Telegram надсилає оновлення на сайт (webhook).
    # Локально бот — окремий контейнер (polling), тут нічого не вмикаємо.
    app.state.telegram = await telegram_webhook.start() if PRODUCTION else None
    yield
    if app.state.telegram is not None:
        await app.state.telegram.close()
    await db.close_db()


app = FastAPI(
    title="Car Finance — Admin API",
    description=(
        "API для web-адмінки: перегляд і керування фінансовими операціями по авто "
        "в базі Neon PostgreSQL. Помилки — JSON з текстом для людини: {\"detail\": \"...\"}."
    ),
    version="0.2.0",
    lifespan=lifespan,
    # Опис API (/docs) — лише локально: в інтернеті він не потрібен і підказує, що атакувати
    docs_url=None if PRODUCTION else "/docs",
    redoc_url=None if PRODUCTION else "/redoc",
    openapi_url=None if PRODUCTION else "/openapi.json",
)


# ---------- Помилки: завжди JSON з поясненням українською ----------

# Помилки спільної логіки (app/errors.py) → HTTP-статус
ERROR_STATUS = {
    ValidationError: 422,  # неправильні дані
    NotFoundError: 404,  # немає такого авто / операції / категорії
    ConflictError: 409,  # суперечить записаному: другий продаж авто
    RateUnavailableError: 503,  # сайт НБУ не відповів
    AiUnavailableError: 503,  # Gemini не налаштовано, перевантажений чи не відповів
    AiQuotaError: 429,  # вичерпано безкоштовний ліміт Gemini
    AiBadResponseError: 502,  # відповідь моделі не пройшла перевірку
    AiBusyError: 409,  # аналіз цих даних уже виконується / AI-чат ще відповідає
    RateLimitError: 429,  # забагато повідомлень в AI-чат за хвилину
}

# Якщо дані не пройшли навіть перевірку формату (не число, не та дата, поле відсутнє)
FIELD_ERRORS = {
    "body": "Надішліть дані операції у форматі JSON.",
    "car_id": "Оберіть авто.",
    "type": "Тип операції має бути income (дохід) або expense (витрата).",
    "category_id": "Оберіть категорію.",
    "date": "Вкажіть дату операції у форматі РРРР-ММ-ДД.",
    "amount": "Сума має бути числом, більшим за 0.",
    "currency": "Валюта має бути UAH (гривня) або USD (долар).",
    "description": "Опис має бути текстом.",
    "owner_id": "Оберіть власника авто.",
    "brand": "Вкажіть марку авто.",
    "model": "Вкажіть модель авто.",
    "year": "Рік випуску має бути числом, наприклад 2018.",
    "vin": "VIN має бути текстом.",
    "mileage": "Пробіг має бути цілим числом кілометрів, наприклад 125000.",
    "photo": "Оберіть файл з фото авто.",
    "limit": "limit — ціле число від 1 до 500.",
    "offset": "offset — ціле число від 0.",
    "password": "Введіть пароль.",
    "message": f"Напишіть повідомлення — до {chat.MAX_MESSAGE_CHARS} символів.",
    "thread_id": "thread_id — текст до 64 символів (його повертає попередня відповідь чату).",
}


# ---------- Захист: без входу — лише вхід і /api/health ----------

# Адреси, доступні без входу. Усі інші /api/... — тільки з дійсною сесією,
# тож нові endpoint-и захищені автоматично, навіть якщо про це забути.
# Webhook Telegram — теж без сесії: його захищає секретний заголовок (перевірка в самому endpoint).
PUBLIC_PATHS = {"/api/health", "/api/ping", "/api/login", "/api/logout", "/api/login/telegram", telegram_webhook.WEBHOOK_PATH}


@app.middleware("http")
async def require_session(request: Request, call_next):
    path = request.url.path
    session = auth.read_session(request.cookies.get(auth.COOKIE_NAME))
    if path.startswith("/api/") and path not in PUBLIC_PATHS and session is None:
        return JSONResponse(status_code=401, content={"detail": "Потрібно увійти на сайт."})
    request.state.session = session
    return await call_next(request)


def current_session(request: Request) -> auth.Session:
    """Хто увійшов — для кожного захищеного endpoint (middleware вже перевірив сесію)."""
    return request.state.session


# Параметр endpoint-а: viewer.owner_id — межі даних (None — адміністратор, усе; число — лише свої)
Viewer = Annotated[auth.Session, Depends(current_session)]


def chat_client(viewer: auth.Session) -> str:
    """Хто пише в AI-чат — для ліміту повідомлень за хвилину (кожен користувач — свій)."""
    return "web" if viewer.via_password else f"web:{viewer.user_id}"


@app.exception_handler(AppError)
async def app_error(_: Request, error: AppError) -> JSONResponse:
    """Дію не виконано через дані чи правила обліку — пояснюємо чому."""
    status_code = next(
        (code for error_class, code in ERROR_STATUS.items() if isinstance(error, error_class)), 400
    )
    return JSONResponse(status_code=status_code, content={"detail": error.message})


@app.exception_handler(RequestValidationError)
async def request_validation_error(_: Request, error: RequestValidationError) -> JSONResponse:
    """Замість технічного списку помилок FastAPI — коротке пояснення по кожному полю."""
    messages = []
    for item in error.errors():
        field = str(item["loc"][-1]) if item["loc"] else "body"
        if item["loc"] and item["loc"][0] == "path":
            # /api/transactions/abc, /api/cars/abc
            message = "Номер в адресі запиту має бути цілим числом."
        else:
            message = FIELD_ERRORS.get(field, f"Неправильне значення поля {field}.")
        if message not in messages:
            messages.append(message)
    return JSONResponse(
        status_code=422,
        # errors — технічні подробиці для розробника (видно в /docs і в DevTools)
        content={"detail": " ".join(messages), "errors": jsonable_encoder(error.errors())},
    )


@app.exception_handler(SQLAlchemyError)
async def database_error(_: Request, error: SQLAlchemyError) -> JSONResponse:
    """База недоступна чи запит упав — відповідаємо JSON, а не HTML-сторінкою помилки."""
    logger.error("Помилка бази даних: %s", type(error).__name__)
    return JSONResponse(status_code=503, content={"detail": "База даних тимчасово недоступна"})


# ---------- Схеми відповідей ----------


class TransactionOut(BaseModel):
    id: int
    date: date
    type: Literal["income", "expense"]
    car_id: int | None
    car: str | None
    category_id: int
    category: str
    # Сума так, як її ввели (у боті чи на сайті), і валюта введення
    amount: Money
    currency: Literal["UAH", "USD"]
    # Курс НБУ на дату операції і суми в обох валютах за ним
    usd_rate: Money
    amount_uah: Money
    amount_usd: Money
    description: str | None
    created_at: datetime


class TransactionIn(BaseModel):
    """Дані з форми операції — для створення і для зміни."""

    car_id: int = Field(description="Авто, до якого належить операція")
    type: Literal["income", "expense"] = Field(description="income — дохід (продаж), expense — витрата")
    category_id: int = Field(description="Категорія того ж типу — див. GET /api/categories")
    # Annotated, а не «= Field(...)»: поле й тип мають однакову назву date
    date: Annotated[date, Field(description="Дата операції; не в майбутньому")]
    amount: Decimal = Field(description="Сума більше 0, до 2 знаків після коми", examples=[450])
    currency: Literal["UAH", "USD"] = Field(description="Валюта, в якій введено суму")
    description: str | None = Field(default=None, description="Опис, до 500 символів")


class CategoryOut(BaseModel):
    id: int
    name: str
    type: Literal["income", "expense"]


class MoneyOut(BaseModel):
    uah: Money
    usd: Money


class SummaryOut(BaseModel):
    total_income: MoneyOut
    total_expense: MoneyOut
    balance: MoneyOut
    transactions_count: int


class UserOut(BaseModel):
    """Користувач Telegram-бота — власник авто."""

    id: int
    name: str


class CarIn(BaseModel):
    """Дані з форми авто — для створення і для зміни."""

    owner_id: int | None = Field(
        default=None,
        description="Власник — користувач бота, див. GET /api/users. Обирає лише адміністратор; користувач — завжди сам",
    )
    brand: str = Field(description="Марка, до 50 символів", examples=["BMW"])
    model: str = Field(description="Модель, до 50 символів", examples=["X5"])
    year: int = Field(description="Рік випуску", examples=[2018])
    vin: str | None = Field(default=None, description="Необов'язково: 17 символів, без I, O, Q")
    mileage: int | None = Field(default=None, description="Необов'язково: пробіг, км (0 … 2 000 000)", examples=[125000])


class CarSavedOut(BaseModel):
    """Авто після створення чи зміни. Повну картку з сумами дає GET /api/cars."""

    id: int
    title: str
    brand: str
    model: str
    year: int
    vin: str | None
    mileage: int | None
    owner_id: int
    owner: str


class CarOut(BaseModel):
    id: int
    title: str
    brand: str
    model: str
    year: int
    vin: str | None
    # Пробіг, км; None — не вказано
    mileage: int | None
    owner_id: int
    owner: str
    # Власне фото авто (з бота чи сайту) — адреса з ?v=…, щоб після заміни не показувалось старе з кешу.
    # None — фото немає, тоді показуємо фото моделі з Вікіпедії (image_url)
    photo_url: str | None
    sold: bool
    sale_date: date | None
    expenses: MoneyOut
    income: MoneyOut
    # Прибуток рахуємо лише після продажу: до того це просто вкладені гроші
    profit: MoneyOut | None
    transactions_count: int
    # Фото моделі з Вікіпедії (може бути відсутнім)
    image_url: str | None
    image_page_title: str | None
    image_page_url: str | None


# ---------- Endpoint-и ----------


# /healthz — та сама перевірка під поширеною назвою (z — щоб не збігтися зі сторінкою сайту).
# HEAD — для curl -I і сервісів моніторингу, які питають лише заголовки.
@app.api_route("/api/health", methods=["GET", "HEAD"], summary="Чи працює API і чи доступна база (без входу)")
@app.api_route("/healthz", methods=["GET", "HEAD"], include_in_schema=False)
async def health() -> dict:
    await db.check_db()
    return {"status": "ok"}


# Лише «сервер працює» — без бази. Для Render (Health Check Path) і будильника cron-job.org:
# вони звертаються постійно, і перевірка бази щоразу не давала б заснути Neon (ліміт годин роботи).
# Базу сервер і так перевіряє під час старту (lifespan → check_db): без неї деплой не запуститься.
@app.api_route("/api/ping", methods=["GET", "HEAD"], summary="Чи працює сервер (без бази й без входу)")
async def ping() -> dict:
    return {"status": "ok"}


# include_in_schema=False: службова адреса для Telegram, у описі API її не показуємо
@app.post(telegram_webhook.WEBHOOK_PATH, include_in_schema=False)
async def telegram_update(request: Request) -> Response:
    hook: telegram_webhook.WebhookBot | None = request.app.state.telegram
    if hook is None:  # локально або бот на сервері не увімкнувся
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    if not hook.secret_ok(request.headers.get(telegram_webhook.TELEGRAM_CHECK_HEADER)):
        logger.warning("Запит на webhook без правильного секрету — відхилено")
        return JSONResponse(status_code=403, content={"detail": "Forbidden"})
    try:
        hook.accept(await request.json())
    except ValueError:  # не JSON або не схоже на оновлення Telegram
        return JSONResponse(status_code=400, content={"detail": "Bad Request"})
    return Response(status_code=200)


class LoginIn(BaseModel):
    password: str = Field(description="Пароль адмінки — значення ADMIN_PASSWORD з .env")


@app.post(
    "/api/login",
    status_code=204,
    summary="Вхід в адмінку",
    description="Правильний пароль — сесія в cookie (HttpOnly) на 12 годин.",
    responses={
        401: {"description": "Неправильний пароль"},
        429: {"description": "Забагато невдалих спроб — зачекайте хвилину"},
        503: {"description": "ADMIN_PASSWORD не задано в .env"},
    },
)
async def login(body: LoginIn) -> Response:
    if auth.problem():
        return JSONResponse(status_code=503, content={"detail": auth.problem()})
    if auth.too_many_attempts():
        return JSONResponse(
            status_code=429, content={"detail": "Забагато невдалих спроб. Зачекайте хвилину й спробуйте ще раз."}
        )
    if not auth.check_password(body.password):
        await asyncio.sleep(1)  # уповільнюємо підбір пароля
        return JSONResponse(status_code=401, content={"detail": "Неправильний пароль."})

    response = Response(status_code=204)
    set_session_cookie(response, auth.new_session())
    logger.info("Вхід на сайт паролем (адміністратор)")
    return response


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        auth.COOKIE_NAME,
        token,
        max_age=auth.SESSION_SECONDS,
        httponly=True,  # JavaScript сторінки cookie не бачить
        samesite="strict",  # інші сайти не можуть надіслати запит з цим cookie
        path="/api",
        secure=PRODUCTION,  # в інтернеті — лише через HTTPS; локально http://localhost
    )


# ---------- Вхід через Telegram-бота (app/web_login.py) ----------

# «Квиток» браузера, який чекає підтвердження в боті: лише цей браузер отримає сесію
LOGIN_WAIT_COOKIE = "login_wait"
LOGIN_WAIT_PATH = "/api/login/telegram"
# Не більше стількох нових запитів на вхід за хвилину з однієї адреси — щоб не засмічувати базу.
# Ліміт окремий для кожної адреси: хтось один, заповнивши свій, не заблокує вхід іншим.
LOGIN_STARTS_PER_MINUTE = 10
# Запасний загальний ліміт: адресу за проксі можна підробити, а кожен запит — рядок у базі.
# Звичайні люди до нього не доходять; він не дає засмітити базу тисячами запитів.
LOGIN_STARTS_TOTAL_PER_MINUTE = 120
_login_starts: dict[str, deque[float]] = {}
_all_login_starts: deque[float] = deque()


def client_address(request: Request) -> str:
    """Адреса відвідувача — для ліміту спроб входу.

    Локально — адреса з'єднання. На Render між браузером і нами стоять проксі (Cloudflare,
    балансувальник), тому адреса з'єднання — адреса проксі; справжню вони передають у
    заголовках: True-Client-IP (Cloudflare) або перша в X-Forwarded-For.
    """
    if PRODUCTION:
        for value in (request.headers.get("true-client-ip"), request.headers.get("x-forwarded-for")):
            first = (value or "").split(",")[0].strip()
            if first:
                return first[:64]
    return request.client.host if request.client else "unknown"


def _within_minute(times: deque[float], now: float) -> deque[float]:
    while times and now - times[0] > 60:
        times.popleft()
    return times


def login_start_allowed(address: str) -> bool:
    now = time.monotonic()
    # Прибираємо адреси, з яких давно не входили, — щоб словник не ріс без кінця
    for key in [key for key, times in _login_starts.items() if not times or now - times[-1] > 60]:
        del _login_starts[key]
    times = _within_minute(_login_starts.setdefault(address, deque()), now)
    if len(times) >= LOGIN_STARTS_PER_MINUTE:
        return False
    if len(_within_minute(_all_login_starts, now)) >= LOGIN_STARTS_TOTAL_PER_MINUTE:
        logger.warning("Загальний ліміт спроб входу через Telegram вичерпано — можлива атака")
        return False
    times.append(now)
    _all_login_starts.append(now)
    return True


class TelegramLoginOut(BaseModel):
    link: str = Field(description="Посилання на бота: відкрити й натиснути «Підтвердити вхід»")
    code: str = Field(description="Код перевірки — той самий бот покаже в повідомленні")
    expires_in: int = Field(description="Скільки секунд діє запит")


class TelegramLoginStatus(BaseModel):
    status: Literal["pending", "confirmed", "rejected", "expired", "used", "unknown"]
    detail: str


LOGIN_STATUS_TEXT = {
    web_login.PENDING: "Чекаю підтвердження в Telegram…",
    web_login.CONFIRMED: "Вхід підтверджено.",
    web_login.REJECTED: "Вхід відхилено в Telegram.",
    web_login.EXPIRED: "Час на підтвердження минув. Спробуйте ще раз.",
    web_login.USED: "Цей запит на вхід уже використано. Спробуйте ще раз.",
    web_login.UNKNOWN: "Запиту на вхід не знайдено. Натисніть «Увійти через Telegram» ще раз.",
}


@app.post(
    "/api/login/telegram",
    response_model=TelegramLoginOut,
    summary="Почати вхід через Telegram",
    description=(
        "Створює запит на вхід: посилання на бота й код перевірки. Браузер отримує свій секрет "
        "у cookie (HttpOnly) — лише він отримає сесію, коли вхід підтвердять у боті."
    ),
    responses={429: {"description": "Забагато спроб входу"}, 503: {"description": "Вхід не налаштовано"}},
)
async def start_telegram_login(request: Request) -> Response:
    if auth.problem():
        return JSONResponse(status_code=503, content={"detail": auth.problem()})
    bot_username = (os.getenv("BOT_USERNAME") or "").strip().lstrip("@")
    if not bot_username:
        return JSONResponse(
            status_code=503,
            content={"detail": "Вхід через Telegram не налаштовано: додайте BOT_USERNAME у файл .env і перезапустіть API."},
        )
    if not login_start_allowed(client_address(request)):
        return JSONResponse(status_code=429, content={"detail": "Забагато спроб входу. Зачекайте хвилину."})

    login = await web_login.create()
    ttl = int(web_login.LOGIN_TTL.total_seconds())
    response = JSONResponse(
        content=TelegramLoginOut(
            link=f"https://t.me/{bot_username}?start={web_login.START_PREFIX}{login.link_token}",
            code=login.check_code,
            expires_in=ttl,
        ).model_dump()
    )
    response.set_cookie(
        LOGIN_WAIT_COOKIE,
        login.browser_secret,
        max_age=ttl,
        httponly=True,
        samesite="strict",
        path=LOGIN_WAIT_PATH,
        secure=PRODUCTION,
    )
    return response


@app.get(
    "/api/login/telegram",
    response_model=TelegramLoginStatus,
    summary="Чи підтверджено вхід через Telegram",
    description="Сайт питає кожні 2 с. confirmed — сесію видано в cookie (один раз).",
)
async def telegram_login_status(request: Request) -> Response:
    status, user = await web_login.take(request.cookies.get(LOGIN_WAIT_COOKIE))
    response = JSONResponse(content={"status": status, "detail": LOGIN_STATUS_TEXT[status]})
    if status == web_login.CONFIRMED and user is not None:
        set_session_cookie(response, auth.new_session(user.id, user.telegram_id))
        logger.info(
            "Вхід на сайт через Telegram: user_id=%s%s", user.id, " (адміністратор)" if auth.is_admin_telegram(user.telegram_id) else ""
        )
    if status != web_login.PENDING:
        response.delete_cookie(LOGIN_WAIT_COOKIE, path=LOGIN_WAIT_PATH, httponly=True, samesite="strict")
    return response


@app.post("/api/logout", status_code=204, summary="Вийти з сайту")
async def logout() -> Response:
    response = Response(status_code=204)
    response.delete_cookie(auth.COOKIE_NAME, path="/api", httponly=True, samesite="strict")
    return response


class MeOut(BaseModel):
    user_id: int | None = Field(description="Номер користувача; null — вхід за паролем")
    name: str
    is_admin: bool
    via: Literal["telegram", "password"]


@app.get("/api/me", response_model=MeOut, summary="Хто увійшов", description="Ім'я й роль — для шапки сайту.")
async def me(viewer: Viewer) -> MeOut:
    if viewer.via_password:
        return MeOut(user_id=None, name="Адміністратор", is_admin=True, via="password")
    async with db.session_factory() as session:
        user = await session.get(User, viewer.user_id)
    return MeOut(
        user_id=viewer.user_id,
        name=user_name(user) if user else "Користувач",
        is_admin=viewer.is_admin,
        via="telegram",
    )


class TypeCounts(BaseModel):
    """Скільки операцій кожного типу — для лічильників на кнопках фільтра."""

    all: int
    income: int
    expense: int


class TransactionPage(BaseModel):
    """Одна сторінка операцій. Фільтр і сторінки рахує база (SQL), а не браузер."""

    items: list[TransactionOut]
    # Скільки операцій підходить під фільтр — щоб показати «1–20 з 45» і кнопки сторінок
    total: int
    # Лічильники всіх типів (без урахування type) — для кнопок «Усі / Доходи / Витрати»
    counts: TypeCounts
    limit: int
    offset: int


@app.get(
    "/api/transactions",
    response_model=TransactionPage,
    summary="Операції сторінками",
    description=(
        "Нові зверху (за датою операції). Фільтр за типом і сторінки рахуються в SQL: "
        "income — дохід (продаж авто), expense — витрата. "
        "Приклад: ?car_id=4&type=expense&limit=20&offset=20 — друга сторінка витрат авто 4."
    ),
)
async def list_transactions(
    viewer: Viewer,
    car_id: Annotated[int | None, Query(description="Лише операції цього авто")] = None,
    type: Annotated[
        Literal["income", "expense"] | None, Query(description="Лише доходи або лише витрати")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500, description="Скільки операцій на сторінці")] = 20,
    offset: Annotated[int, Query(ge=0, description="Скільки операцій пропустити (початок сторінки)")] = 0,
) -> TransactionPage:
    # Умови, спільні для сторінки й лічильників
    where = [Transaction.car_id == car_id] if car_id is not None else []
    if viewer.owner_id is not None:
        # Користувач — лише свої операції (операції авто завжди належать власнику авто)
        where.append(Transaction.user_id == viewer.owner_id)

    page_stmt = (
        select(Transaction, Category, Car)
        .join(Category, Category.id == Transaction.category_id)
        .outerjoin(Car, Car.id == Transaction.car_id)
        .where(*where)
        .order_by(Transaction.operation_date.desc(), Transaction.id.desc())
        .limit(limit)
        .offset(offset)
    )
    if type is not None:
        page_stmt = page_stmt.where(Category.type == type)

    # Лічильники по типах — одним запитом GROUP BY, з бази, а не з уже завантажених рядків
    counts_stmt = (
        select(Category.type, func.count(Transaction.id))
        .join(Category, Category.id == Transaction.category_id)
        .where(*where)
        .group_by(Category.type)
    )

    async with db.session_factory() as session:
        rows = (await session.execute(page_stmt)).all()
        by_type = dict((await session.execute(counts_stmt)).all())

    counts = TypeCounts(
        all=sum(by_type.values()), income=by_type.get(INCOME, 0), expense=by_type.get(EXPENSE, 0)
    )
    return TransactionPage(
        items=[transaction_out(t, category, car) for t, category, car in rows],
        total=counts.all if type is None else getattr(counts, type),
        counts=counts,
        limit=limit,
        offset=offset,
    )


def transaction_out(t: Transaction, category: Category, car: Car | None) -> TransactionOut:
    return TransactionOut(
        id=t.id,
        date=t.operation_date,
        type=category.type,
        car_id=t.car_id,
        car=f"{car.brand} {car.model} {car.year}" if car else None,
        category_id=t.category_id,
        category=category.name,
        amount=t.amount,
        currency=t.currency,
        usd_rate=t.usd_rate,
        amount_uah=t.amount_uah,
        amount_usd=t.amount_usd,
        description=t.description,
        created_at=t.created_at,
    )


async def saved_transaction_out(session: AsyncSession, t: Transaction) -> TransactionOut:
    """Операція після запису — з назвою категорії й авто, як у списку."""
    await session.refresh(t)  # created_at ставить база — читаємо його звідти
    category = await session.get(Category, t.category_id)
    car = await session.get(Car, t.car_id) if t.car_id else None
    return transaction_out(t, category, car)


ERROR_RESPONSES = {
    404: {"description": "Авто, операцію чи категорію не знайдено"},
    409: {"description": "Суперечить записаному: авто вже продано"},
    422: {"description": "Неправильні дані: сума, дата, тип, категорія"},
    503: {"description": "Немає курсу НБУ або база недоступна"},
}


@app.post(
    "/api/transactions",
    response_model=TransactionOut,
    status_code=201,
    summary="Створити операцію",
    description=(
        "Перевіряє дані, бере курс НБУ на дату операції і зберігає операцію. "
        "Дохід (продаж) — лише один на авто."
    ),
    responses=ERROR_RESPONSES,
)
async def create_transaction(body: TransactionIn, viewer: Viewer) -> TransactionOut:
    async with db.session_factory() as session:
        t = await services.create_transaction(
            session,
            car_id=body.car_id,
            category_id=body.category_id,
            operation_date=body.date,
            amount=body.amount,
            currency=body.currency,
            description=body.description,
            type_=body.type,
            owner_id=viewer.owner_id,
        )
        await session.commit()
        result = await saved_transaction_out(session, t)
    logger.info("Створено операцію id=%s (%s) car_id=%s", t.id, body.type, t.car_id)
    return result


@app.put(
    "/api/transactions/{transaction_id}",
    response_model=TransactionOut,
    summary="Змінити операцію",
    description=(
        "Передаються всі поля форми. Тип змінити не можна. Нова дата — новий курс НБУ; "
        "та сама дата — курс лишається, перераховуються суми."
    ),
    responses=ERROR_RESPONSES,
)
async def update_transaction(
    transaction_id: Annotated[int, Path(description="Номер операції")], body: TransactionIn, viewer: Viewer
) -> TransactionOut:
    async with db.session_factory() as session:
        t = await services.update_transaction(
            session,
            transaction_id,
            car_id=body.car_id,
            category_id=body.category_id,
            operation_date=body.date,
            amount=body.amount,
            currency=body.currency,
            description=body.description,
            type_=body.type,
            owner_id=viewer.owner_id,
        )
        await session.commit()
        result = await saved_transaction_out(session, t)
    logger.info("Змінено операцію id=%s", transaction_id)
    return result


@app.delete(
    "/api/transactions/{transaction_id}",
    status_code=204,
    summary="Видалити операцію",
    description="Назавжди. Якщо це продаж — авто знову стає непроданим.",
    responses={404: ERROR_RESPONSES[404]},
)
async def delete_transaction(
    transaction_id: Annotated[int, Path(description="Номер операції")], viewer: Viewer
) -> Response:
    async with db.session_factory() as session:
        await services.delete_transaction(session, transaction_id, owner_id=viewer.owner_id)
        await session.commit()
    logger.info("Видалено операцію id=%s", transaction_id)
    return Response(status_code=204)


@app.get(
    "/api/categories",
    response_model=list[CategoryOut],
    summary="Категорії операцій",
    description="Для форми: expense — витрати, income — доходи (продаж авто).",
)
async def list_categories() -> list[CategoryOut]:
    async with db.session_factory() as session:
        categories = (await session.scalars(select(Category).order_by(Category.id))).all()
    return [CategoryOut(id=c.id, name=c.name, type=c.type) for c in categories]


@app.get(
    "/api/summary",
    response_model=SummaryOut,
    summary="Фінансове зведення",
    description="Доходи, витрати й баланс (доходи − витрати) у гривнях і доларах за всіма операціями.",
)
async def summary(viewer: Viewer) -> SummaryOut:
    stmt = (
        select(
            Category.type,
            func.coalesce(func.sum(Transaction.amount_uah), 0),
            func.coalesce(func.sum(Transaction.amount_usd), 0),
            func.count(Transaction.id),
        )
        .join(Category, Category.id == Transaction.category_id)
        .group_by(Category.type)
    )
    if viewer.owner_id is not None:
        stmt = stmt.where(Transaction.user_id == viewer.owner_id)
    async with db.session_factory() as session:
        rows = (await session.execute(stmt)).all()

    totals = {INCOME: (Decimal(0), Decimal(0)), EXPENSE: (Decimal(0), Decimal(0))}
    count = 0
    for type_, total_uah, total_usd, n in rows:
        totals[type_] = (Decimal(total_uah), Decimal(total_usd))
        count += n

    income_uah, income_usd = totals[INCOME]
    expense_uah, expense_usd = totals[EXPENSE]
    return SummaryOut(
        total_income=MoneyOut(uah=income_uah, usd=income_usd),
        total_expense=MoneyOut(uah=expense_uah, usd=expense_usd),
        balance=MoneyOut(uah=income_uah - expense_uah, usd=income_usd - expense_usd),
        transactions_count=count,
    )


@app.get(
    "/api/cars",
    response_model=list[CarOut],
    summary="Авто з окремою калькуляцією",
    description=(
        "Кожне авто — окремо: свої витрати, дохід від продажу і прибуток. "
        "Операції авто — GET /api/transactions?car_id=<id>."
    ),
)
async def list_cars(viewer: Viewer) -> list[CarOut]:
    cars_stmt = select(Car, User).join(User, User.id == Car.user_id).order_by(Car.id)
    if viewer.owner_id is not None:
        cars_stmt = cars_stmt.where(Car.user_id == viewer.owner_id)
    totals_stmt = (
        select(
            Transaction.car_id,
            Category.type,
            func.coalesce(func.sum(Transaction.amount_uah), 0),
            func.coalesce(func.sum(Transaction.amount_usd), 0),
            func.count(Transaction.id),
            func.max(Transaction.operation_date),
        )
        .join(Category, Category.id == Transaction.category_id)
        .where(Transaction.car_id.is_not(None))
        .group_by(Transaction.car_id, Category.type)
    )
    async with db.session_factory() as session:
        cars_rows = (await session.execute(cars_stmt)).all()
        totals_rows = (await session.execute(totals_stmt)).all()
    cars = [car for car, _ in cars_rows]
    owners = {car.id: user for car, user in cars_rows}
    # Власні фото: лише номер авто й час зміни, без самої картинки
    async with db.session_factory() as session:
        photo_versions = dict((await session.execute(select(CarPhoto.car_id, CarPhoto.updated_at))).all())

    # {car_id: {type: (uah, usd, count, last_date)}}
    totals: dict[int, dict[str, tuple]] = {}
    for car_id, type_, total_uah, total_usd, n, last_date in totals_rows:
        totals.setdefault(car_id, {})[type_] = (Decimal(total_uah), Decimal(total_usd), n, last_date)

    # Картинки з Вікіпедії — лише для авто без власного фото; паралельно й з кешем
    async def wiki_image(car: Car):
        if car.id in photo_versions:
            return None
        return await asyncio.to_thread(find_car_image, car.brand, car.model)

    images = await asyncio.gather(*(wiki_image(car) for car in cars))

    result = []
    for car, image in zip(cars, images):
        car_totals = totals.get(car.id, {})
        exp_uah, exp_usd, exp_n, _ = car_totals.get(EXPENSE, (Decimal(0), Decimal(0), 0, None))
        inc_uah, inc_usd, inc_n, sale_date = car_totals.get(INCOME, (Decimal(0), Decimal(0), 0, None))
        sold = inc_n > 0
        result.append(
            CarOut(
                id=car.id,
                title=f"{car.brand} {car.model} {car.year}",
                brand=car.brand,
                model=car.model,
                year=car.year,
                vin=car.vin,
                mileage=car.mileage,
                owner_id=car.user_id,
                owner=user_name(owners[car.id]),
                photo_url=photo_url(car.id, photo_versions.get(car.id)),
                sold=sold,
                sale_date=sale_date,
                expenses=MoneyOut(uah=exp_uah, usd=exp_usd),
                income=MoneyOut(uah=inc_uah, usd=inc_usd),
                profit=MoneyOut(uah=inc_uah - exp_uah, usd=inc_usd - exp_usd) if sold else None,
                transactions_count=exp_n + inc_n,
                image_url=image.url if image else None,
                image_page_title=image.page_title if image else None,
                image_page_url=image.page_url if image else None,
            )
        )
    return result


# ---------- Власники й авто ----------


def user_name(user: User) -> str:
    """Як показувати власника: ім'я з Telegram і @username."""
    name = user.first_name or "Без імені"
    return f"{name} (@{user.username})" if user.username else name


def car_saved_out(car: Car, owner: User) -> CarSavedOut:
    return CarSavedOut(
        id=car.id,
        title=f"{car.brand} {car.model} {car.year}",
        brand=car.brand,
        model=car.model,
        year=car.year,
        vin=car.vin,
        mileage=car.mileage,
        owner_id=car.user_id,
        owner=user_name(owner),
    )


CAR_ERROR_RESPONSES = {
    404: {"description": "Авто чи власника не знайдено"},
    409: {"description": "Авто з таким VIN уже є"},
    422: {"description": "Неправильні дані: марка, модель, рік, VIN"},
}


@app.get(
    "/api/users",
    response_model=list[UserOut],
    summary="Користувачі бота — власники авто",
    description="Для поля «Власник» у формі авто. Користувач бачить лише себе, адміністратор — усіх.",
)
async def list_users(viewer: Viewer) -> list[UserOut]:
    stmt = select(User).order_by(User.id)
    if viewer.owner_id is not None:
        stmt = stmt.where(User.id == viewer.owner_id)
    async with db.session_factory() as session:
        users = (await session.scalars(stmt)).all()
    return [UserOut(id=u.id, name=user_name(u)) for u in users]


def car_owner(body_owner_id: int | None, viewer: auth.Session) -> int | None:
    """Власник авто з форми: адміністратор обирає будь-кого, користувач — лише себе."""
    if viewer.owner_id is None:
        return body_owner_id
    if body_owner_id not in (None, viewer.owner_id):
        raise ValidationError("Обрати іншого власника авто може лише адміністратор.")
    return viewer.owner_id


@app.post(
    "/api/cars",
    response_model=CarSavedOut,
    status_code=201,
    summary="Додати авто",
    description="Власник бачитиме це авто і в Telegram-боті.",
    responses=CAR_ERROR_RESPONSES,
)
async def create_car(body: CarIn, viewer: Viewer) -> CarSavedOut:
    owner_id = car_owner(body.owner_id, viewer)
    if owner_id is None:
        raise ValidationError("Оберіть власника авто.")
    async with db.session_factory() as session:
        car = await services.create_car(
            session, owner_id, body.brand, body.model, body.year, body.vin, mileage=body.mileage
        )
        await session.commit()
        owner = await session.get(User, car.user_id)
    logger.info("Додано авто id=%s власник user_id=%s", car.id, car.user_id)
    return car_saved_out(car, owner)


@app.put(
    "/api/cars/{car_id}",
    response_model=CarSavedOut,
    summary="Змінити авто",
    description=(
        "Марка, модель, рік, VIN і власник. Якщо змінити власника — операції авто "
        "переходять до нього разом з авто."
    ),
    responses=CAR_ERROR_RESPONSES,
)
async def update_car(
    car_id: Annotated[int, Path(description="Номер авто")], body: CarIn, viewer: Viewer
) -> CarSavedOut:
    async with db.session_factory() as session:
        car = await services.update_car(
            session, car_id, body.brand, body.model, body.year, body.vin,
            owner_id=viewer.owner_id, new_owner_id=car_owner(body.owner_id, viewer), mileage=body.mileage,
        )
        await session.commit()
        owner = await session.get(User, car.user_id)
    logger.info("Змінено авто id=%s", car_id)
    return car_saved_out(car, owner)


@app.delete(
    "/api/cars/{car_id}",
    status_code=204,
    summary="Видалити авто",
    description="Назавжди, разом з усіма операціями авто (витрати й продаж).",
    responses={404: CAR_ERROR_RESPONSES[404]},
)
async def delete_car(car_id: Annotated[int, Path(description="Номер авто")], viewer: Viewer) -> Response:
    async with db.session_factory() as session:
        removed = await services.delete_car(session, car_id, owner_id=viewer.owner_id)
        await session.commit()
    logger.info("Видалено авто id=%s разом з %s операціями", car_id, removed)
    return Response(status_code=204)


# ---------- AI-аналіз (Gemini) ----------


class AnalyzeIn(BaseModel):
    car_id: int | None = Field(default=None, description="Авто; порожнє — аналіз усіх авто разом")


AI_ERROR_RESPONSES = {
    404: {"description": "Авто не знайдено"},
    409: {"description": "Аналіз цих даних уже виконується"},
    422: {"description": "Операцій ще немає"},
    429: {"description": "Вичерпано ліміт безкоштовних запитів до Gemini"},
    502: {"description": "Відповідь моделі не пройшла перевірку"},
    503: {"description": "Gemini не налаштовано, перевантажений чи не відповів"},
}


@app.post(
    "/api/ai/analyze-transactions",
    response_model=ai.AnalysisView,
    summary="Запустити AI-аналіз операцій",
    description=(
        "Backend читає операції з Neon, рахує цифри в SQL, викликає Gemini (відповідь — строго JSON "
        "за схемою), перевіряє відповідь і зберігає її. car_id — одне авто; без car_id — усі авто. "
        "Запускається лише вручну; поки аналіз виконується, повторний запуск заблоковано."
    ),
    responses=AI_ERROR_RESPONSES,
)
async def analyze_transactions(body: AnalyzeIn, viewer: Viewer) -> ai.AnalysisView:
    return await ai.analyze(car_id=body.car_id, owner_id=viewer.owner_id)


@app.get(
    "/api/ai/analysis",
    response_model=ai.AnalysisView | None,
    summary="Останній збережений AI-аналіз",
    description="Без запиту до Gemini. null — аналізу ще не було. stale = true — операції змінилися після аналізу.",
    responses={404: {"description": "Авто не знайдено"}},
)
async def latest_analysis(
    viewer: Viewer,
    car_id: Annotated[int | None, Query(description="Авто; порожнє — аналіз усіх авто")] = None,
) -> ai.AnalysisView | None:
    return await ai.latest(car_id=car_id, owner_id=viewer.owner_id)


# ---------- AI-чат з пам'яттю (LangGraph + Gemini + read-only tools) ----------


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=chat.MAX_MESSAGE_CHARS, description="Питання користувача")
    thread_id: str | None = Field(
        default=None, max_length=64, description="Розмова з попередньої відповіді; порожнє — нова розмова"
    )
    car_id: int | None = Field(default=None, description="Чат про одне авто; порожнє — про всі авто")


@app.post(
    "/api/ai/chat",
    response_model=chat.ChatReply,
    summary="Повідомлення в AI-чат",
    description=(
        "LangGraph: Gemini відповідає, за потреби викликаючи tools, які лише читають з Neon "
        "(список авто, підсумок за період, витрати за категоріями, найбільші витрати). "
        "Перше повідомлення — без thread_id: backend створить розмову й поверне thread_id; "
        "з ним наступні повідомлення продовжують розмову (пам'ять — в оперативній пам'яті API, "
        "після перезапуску починається нова розмова: new_thread = true). "
        "Поки AI відповідає, наступне повідомлення в цей чат — 409; більше 10 повідомлень за хвилину — 429."
    ),
    responses={
        404: {"description": "Авто не знайдено"},
        409: {"description": "AI ще відповідає на попереднє повідомлення"},
        422: {"description": "Порожнє чи задовге повідомлення"},
        429: {"description": "Забагато повідомлень за хвилину або вичерпано ліміт Gemini"},
        502: {"description": "Gemini не зміг обробити розмову"},
        503: {"description": "Gemini не налаштовано, перевантажений чи не відповів"},
    },
)
async def ai_chat(body: ChatIn, viewer: Viewer) -> chat.ChatReply:
    return await chat.ask(
        body.message, body.thread_id, car_id=body.car_id, owner_id=viewer.owner_id, client=chat_client(viewer)
    )


# ---------- Дії AI: AI пропонує → людина підтверджує → backend виконує ----------

ActionId = Annotated[int, Path(description="Номер запропонованої дії (action_id з відповіді чату)")]

ACTION_ERROR_RESPONSES = {
    404: {"description": "Пропозицію не знайдено (або вона чужа чи з бота, а не з сайту)"},
    409: {"description": "Дію вже підтверджено, скасовано, вона застаріла чи не виконалась"},
}


@app.post(
    "/api/ai/actions/{action_id}/confirm",
    response_model=ai_actions.ActionView,
    summary="Підтвердити дію, запропоновану AI",
    description=(
        "Backend ще раз перевіряє чернетку (є, pending, не застаріла, дозволений тип, рівно потрібні поля) "
        "і виконує її звичайною логікою (app/services.py): ті самі правила й курс НБУ, що й у формах. "
        "Повторне підтвердження нічого не записує (409). Якщо виконати не вдалося — status = failed, "
        "пояснення в error."
    ),
    responses=ACTION_ERROR_RESPONSES,
)
async def confirm_ai_action(action_id: ActionId, viewer: Viewer) -> ai_actions.ActionView:
    return await chat.decide_action(action_id, True, owner_id=viewer.owner_id, client=chat_client(viewer))


@app.post(
    "/api/ai/actions/{action_id}/cancel",
    response_model=ai_actions.ActionView,
    summary="Скасувати дію, запропоновану AI",
    description="Нічого не записується. Повторне скасування — без помилки.",
    responses=ACTION_ERROR_RESPONSES,
)
async def cancel_ai_action(action_id: ActionId, viewer: Viewer) -> ai_actions.ActionView:
    return await chat.decide_action(action_id, False, owner_id=viewer.owner_id, client=chat_client(viewer))


class ActionEditIn(BaseModel):
    """Форма «Змінити» в картці дії: авто й тип дії не змінюються."""

    category_id: int
    date: date
    amount: Decimal
    currency: Literal["UAH", "USD"]
    description: str | None = None


@app.put(
    "/api/ai/actions/{action_id}",
    response_model=ai_actions.ActionView,
    summary="Виправити дію, запропоновану AI (нова чернетка)",
    description=(
        "Нічого не записує в операції: backend перевіряє дані тими самими правилами, що й форми, "
        "і створює нову чернетку (pending) замість цієї — у журналі видно обидві. "
        "Записати — POST .../confirm нової чернетки."
    ),
    responses={**ACTION_ERROR_RESPONSES, 422: {"description": "Неправильні дані або нічого не змінено"}},
)
async def edit_ai_action(action_id: ActionId, body: ActionEditIn, viewer: Viewer) -> ai_actions.ActionView:
    return await chat.edit_action(
        action_id,
        owner_id=viewer.owner_id,
        client=chat_client(viewer),
        category_id=body.category_id,
        operation_date=body.date,
        amount=body.amount,
        currency=body.currency,
        description=body.description,
    )


@app.get(
    "/api/ai/actions",
    response_model=list[ai_actions.ActionView],
    summary="Журнал дій AI (audit log)",
    description=(
        "Останні пропозиції AI з сайту й бота: що запропоновано, коли, хто вирішив і з яким результатом "
        "(pending, confirmed, cancelled, failed, expired). Користувач бачить лише свої дії, адміністратор — усі."
    ),
)
async def list_ai_actions(
    viewer: Viewer,
    limit: Annotated[int, Query(ge=1, le=200, description="Скільки останніх дій")] = 50,
) -> list[ai_actions.ActionView]:
    return await ai_actions.recent(limit, owner_id=viewer.owner_id)


# ---------- Фото авто ----------


def photo_url(car_id: int, updated_at: datetime | None) -> str | None:
    """Адреса фото з версією: після заміни фото адреса інша — браузер не покаже старе з кешу."""
    if updated_at is None:
        return None
    return f"/api/cars/{car_id}/photo?v={int(updated_at.timestamp())}"


class PhotoOut(BaseModel):
    photo_url: str
    width: int
    height: int
    size_bytes: int


@app.get(
    "/api/cars/{car_id}/photo",
    summary="Фото авто (JPEG)",
    response_class=Response,
    responses={200: {"content": {"image/jpeg": {}}}, 404: {"description": "Авто чи фото немає"}},
)
async def get_car_photo(car_id: Annotated[int, Path(description="Номер авто")], viewer: Viewer) -> Response:
    async with db.session_factory() as session:
        photo = await services.get_car_photo(session, car_id, owner_id=viewer.owner_id)
    if photo is None:
        return JSONResponse(status_code=404, content={"detail": "Фото авто ще немає."})
    return Response(
        content=photo.content,
        media_type=photo.content_type,
        # Адреса з ?v=… змінюється разом із фото, тож браузер може довго тримати його в кеші.
        # private — лише браузер цього користувача (фото доступне тільки після входу)
        headers={"Cache-Control": "private, max-age=31536000"},
    )


@app.put(
    "/api/cars/{car_id}/photo",
    response_model=PhotoOut,
    summary="Завантажити чи замінити фото авто",
    description=(
        "multipart/form-data, поле photo: JPEG, PNG або WebP до 15 МБ. Фото стискається до 1600 px "
        "і зберігається без службових даних (EXIF, геолокація). Одне фото на авто — нове замінює старе."
    ),
    responses={404: {"description": "Авто не знайдено"}, 422: {"description": "Це не фото або завелике"}},
)
async def upload_car_photo(
    car_id: Annotated[int, Path(description="Номер авто")],
    photo: Annotated[UploadFile, File(description="Фото авто")],
    viewer: Viewer,
) -> PhotoOut:
    # Читаємо не більше ліміту + 1 байт: більший файл не тягнемо в пам'ять повністю
    data = await photo.read(photos.MAX_UPLOAD_BYTES + 1)
    async with db.session_factory() as session:
        saved = await services.set_car_photo(session, car_id, data, owner_id=viewer.owner_id)
        await session.commit()
    logger.info("Фото авто car_id=%s збережено (%s КБ)", car_id, saved.size_bytes // 1024)
    return PhotoOut(
        photo_url=photo_url(car_id, saved.updated_at),
        width=saved.width,
        height=saved.height,
        size_bytes=saved.size_bytes,
    )


@app.delete(
    "/api/cars/{car_id}/photo",
    status_code=204,
    summary="Видалити фото авто",
    description="Після видалення знову показується фото моделі з Вікіпедії.",
    responses={404: {"description": "Авто не знайдено"}},
)
async def delete_car_photo(car_id: Annotated[int, Path(description="Номер авто")], viewer: Viewer) -> Response:
    async with db.session_factory() as session:
        await services.delete_car_photo(session, car_id, owner_id=viewer.owner_id)
        await session.commit()
    logger.info("Фото авто car_id=%s видалено", car_id)
    return Response(status_code=204)
