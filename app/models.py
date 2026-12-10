"""Таблиці бази даних як класи SQLAlchemy.

Схема й пояснення — у docs/database.md і docs/architecture.md.
Зміни структури бази — тільки через міграції Alembic (папка migrations/).
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Тип категорії
EXPENSE = "expense"
INCOME = "income"

# Категорія доходу від продажу авто (створюється міграцією 0002)
SALE_CATEGORY = "Продаж авто"
# Категорія ціни купівлі авто (міграція 0001) — AI-аналіз перевіряє, чи її не забули записати
PURCHASE_CATEGORY = "Купівля авто"

# AI-аналіз: одного авто або всіх авто разом
SCOPE_CAR = "car"
SCOPE_PORTFOLIO = "portfolio"

# Валюти, в яких можна ввести суму
CURRENCIES = ("UAH", "USD")


class Base(DeclarativeBase):
    """Базовий клас: SQLAlchemy збирає в ньому всі таблиці."""


class User(Base):
    """Користувач Telegram."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    username: Mapped[str | None] = mapped_column(String(64))
    first_name: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Car(Base):
    """Авто, яке користувач пригнав, ремонтує або продає."""

    __tablename__ = "cars"
    __table_args__ = (
        CheckConstraint("mileage is null or mileage between 0 and 2000000", name="ck_cars_mileage_range"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    brand: Mapped[str] = mapped_column(String(50))
    model: Mapped[str] = mapped_column(String(50))
    year: Mapped[int] = mapped_column(SmallInteger)
    vin: Mapped[str | None] = mapped_column(String(17), unique=True)
    # Пробіг у км (міграція 0005); порожнє — невідомий
    mileage: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Category(Base):
    """Категорія операцій, спільна для всіх користувачів: витрата або дохід."""

    __tablename__ = "categories"
    __table_args__ = (
        CheckConstraint("type in ('income', 'expense')", name="ck_categories_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), unique=True)
    type: Mapped[str] = mapped_column(String(10), server_default=EXPENSE)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Transaction(Base):
    """Фінансова операція: витрата на авто або дохід від його продажу."""

    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_transactions_amount_positive"),
        CheckConstraint("currency in ('UAH', 'USD')", name="ck_transactions_currency"),
        CheckConstraint("usd_rate > 0", name="ck_transactions_usd_rate_positive"),
        Index("ix_transactions_user_created", "user_id", "created_at"),
        Index("ix_transactions_operation_date", "operation_date"),
        # Операції авто сторінками, нові зверху (міграція 0003)
        Index("ix_transactions_car_date", "car_id", text("operation_date DESC"), text("id DESC")),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    # Порожнє — загальна операція, не прив'язана до авто
    car_id: Mapped[int | None] = mapped_column(ForeignKey("cars.id"))
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"))
    # Коли операція відбулася (created_at — коли її записали в бота)
    operation_date: Mapped[date] = mapped_column(Date)
    # Сума так, як її ввів користувач, і валюта введення
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3))
    # Офіційний курс НБУ (грн за $1) на дату операції — фіксується назавжди
    usd_rate: Mapped[Decimal] = mapped_column(Numeric(10, 4))
    # Сума в обох валютах за цим курсом
    amount_uah: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    description: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AiAnalysis(Base):
    """Збережений AI-аналіз (Gemini): одного авто або всіх авто разом.

    Показуємо останній; якщо операції змінилися після аналізу (інший data_version) —
    підказуємо запустити заново.
    """

    __tablename__ = "ai_analyses"
    __table_args__ = (
        CheckConstraint("scope in ('car', 'portfolio')", name="ck_ai_analyses_scope"),
        # Аналіз авто — завжди з авто; аналіз усіх авто — без конкретного авто
        CheckConstraint(
            "(scope = 'car' and car_id is not null) or (scope = 'portfolio' and car_id is null)",
            name="ck_ai_analyses_scope_car",
        ),
        Index("ix_ai_analyses_car", "car_id", text("created_at DESC")),
        Index("ix_ai_analyses_portfolio", "scope", "user_id", text("created_at DESC")),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    scope: Mapped[str] = mapped_column(String(10))
    # Аналіз авто: авто. Видалили авто — видаляються і його аналізи (ON DELETE CASCADE)
    car_id: Mapped[int | None] = mapped_column(ForeignKey("cars.id", ondelete="CASCADE"))
    # Аналіз усіх авто: чиї авто (бот — свої); порожнє — усі авто всіх користувачів (адмінка)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    # Якою моделлю зроблено (основна або запасна)
    model: Mapped[str] = mapped_column(String(64))
    # Цифри, пораховані backend-ом у SQL, і перевірена відповідь моделі
    facts: Mapped[dict] = mapped_column(JSONB)
    result: Mapped[dict] = mapped_column(JSONB)
    # «Відбиток» вхідних даних: змінилися операції — інший відбиток
    data_version: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AiAction(Base):
    """Дія, яку запропонував AI-чат, і журнал цих дій (міграція 0006).

    AI створює лише чернетку (status = pending). Операцію записує backend через
    app/services.py, коли людина натисне «Підтвердити» (app/ai_actions.py).
    """

    __tablename__ = "ai_actions"
    __table_args__ = (
        CheckConstraint(
            "action_type in ('create_expense', 'update_transaction', 'delete_transaction')",  # 0007: + delete
            name="ck_ai_actions_type",
        ),
        CheckConstraint(
            "status in ('pending', 'confirmed', 'cancelled', 'failed', 'expired')", name="ck_ai_actions_status"
        ),
        CheckConstraint("source in ('web', 'bot')", name="ck_ai_actions_source"),
        Index("ix_ai_actions_thread_status", "thread_id", "status"),
        Index("ix_ai_actions_created", text("created_at DESC")),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(64))
    action_type: Mapped[str] = mapped_column(String(32))
    # Дані дії — рівно ті поля, які отримає app/services.py
    payload: Mapped[dict] = mapped_column(JSONB)
    # Зміна операції: як вона виглядала до зміни
    previous: Mapped[dict | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(12), server_default="pending")
    # Хто: 'web' — сайт, 'bot' — бот; user_id — користувач (порожнє — адміністратор сайту)
    source: Mapped[str] = mapped_column(String(8))
    user_id: Mapped[int | None] = mapped_column(BigInteger)
    # Без зовнішніх ключів: журнал має пережити видалення авто чи операції
    car_id: Mapped[int | None] = mapped_column(BigInteger)
    transaction_id: Mapped[int | None] = mapped_column(BigInteger)
    warning: Mapped[str | None] = mapped_column(Text)
    result: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CarPhoto(Base):
    """Головне фото авто (одне на авто): стиснуте JPEG без службових даних (EXIF, геолокація).

    Окрема таблиця, щоб звичайні запити до cars не тягнули з бази картинки.
    """

    __tablename__ = "car_photos"

    # Одне фото на авто: номер авто — він же ключ. Видалили авто — видаляється й фото
    car_id: Mapped[int] = mapped_column(ForeignKey("cars.id", ondelete="CASCADE"), primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    content_type: Mapped[str] = mapped_column(String(32))
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    size_bytes: Mapped[int] = mapped_column(Integer)
    # Коли фото змінили — для адреси картинки (?v=…), щоб браузер не показував старе з кешу
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class LoginRequest(Base):
    """Запит на вхід на сайт через Telegram-бота (міграція 0008).

    Сайт створює запит → людина відкриває посилання в боті → бот питає «Підтвердити вхід?»
    → сайт (лише той браузер, що створив запит) отримує сесію. Самі секрети тут не зберігаються —
    лише їхні SHA-256: з бази не можна дістати посилання чи «квиток» браузера.
    """

    __tablename__ = "login_requests"
    __table_args__ = (
        CheckConstraint(
            "status in ('pending', 'confirmed', 'rejected', 'used')", name="ck_login_requests_status"
        ),
        UniqueConstraint("token_hash", name="uq_login_requests_token_hash"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # SHA-256 секрету з посилання t.me/<бот>?start=login_<секрет>
    token_hash: Mapped[str] = mapped_column(String(64))
    # SHA-256 секрету браузера (cookie HttpOnly): сесію отримає лише браузер, що створив запит
    browser_hash: Mapped[str] = mapped_column(String(64))
    # Код перевірки: однаковий на сайті й у боті — людина бачить, що підтверджує саме свій вхід
    check_code: Mapped[str] = mapped_column(String(8))
    # pending → confirmed / rejected; confirmed → used, коли браузер отримав сесію
    status: Mapped[str] = mapped_column(String(12), server_default="pending")
    # Хто відкрив посилання в боті; підтвердити може лише він
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
