"""Вхід на сайт через Telegram-бота — спільне для API (сайт) і бота.

Сайт сам не знає, хто людина в Telegram, тому вхід іде через нашого бота:

    сайт: «Увійти через Telegram» → POST /api/login/telegram
      → backend створює запит (login_requests) і повертає посилання t.me/<бот>?start=login_<секрет>
        і код перевірки (4 цифри); браузеру — свій секрет у cookie HttpOnly
    бот: /start login_<секрет> → «Вхід на сайт. Код на сайті: 4821» [✅ Підтвердити] [❌ Це не я]
    сайт: кожні 2 с питає GET /api/login/telegram → після «Підтвердити» отримує сесію

Захист:
- у базі лише SHA-256 секретів — з бази посилання чи «квиток» браузера не дістати;
- сесію отримує лише браузер, що створив запит (його секрет — у cookie, а не в посиланні):
  хто перехопив посилання, той не увійде;
- код перевірки однаковий на сайті й у боті: якщо хтось надішле вам СВОЄ посилання,
  у боті буде код, якого немає на вашому екрані, — підтверджувати не можна (бот про це попереджає);
- посилання відкриває лише один акаунт Telegram, підтвердити може лише він;
- запит діє LOGIN_TTL і використовується один раз.
"""

import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select

from app import crud, db
from app.models import LoginRequest, User

logger = logging.getLogger(__name__)

LOGIN_TTL = timedelta(minutes=5)
# Префікс параметра /start: t.me/<бот>?start=login_<секрет>
START_PREFIX = "login_"
PENDING, CONFIRMED, REJECTED, USED = "pending", "confirmed", "rejected", "used"
EXPIRED, UNKNOWN = "expired", "unknown"  # стани для сайту; у базі їх немає


class LoginError(Exception):
    """Вхід неможливий — текст для людини (бот показує його як є)."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class NewLogin:
    link_token: str  # секрет для посилання в бот
    browser_secret: str  # секрет браузера — лише в cookie HttpOnly
    check_code: str
    expires_at: datetime


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now().astimezone()


async def create() -> NewLogin:
    """Новий запит на вхід (сайт натиснув «Увійти через Telegram»)."""
    # token_urlsafe — лише A–Z, a–z, 0–9, «-», «_»: саме це дозволяє Telegram у параметрі /start
    login = NewLogin(
        link_token=secrets.token_urlsafe(24),
        browser_secret=secrets.token_urlsafe(32),
        check_code=f"{secrets.randbelow(10_000):04d}",
        expires_at=_now() + LOGIN_TTL,
    )
    async with db.session_factory() as session:
        # Прибирання: старі запити більше не потрібні
        await session.execute(delete(LoginRequest).where(LoginRequest.expires_at < func.now() - timedelta(days=1)))
        session.add(
            LoginRequest(
                token_hash=_hash(login.link_token),
                browser_hash=_hash(login.browser_secret),
                check_code=login.check_code,
                expires_at=login.expires_at,
            )
        )
        await session.commit()
    return login


def _check_open(request: LoginRequest | None) -> LoginRequest:
    if request is None:
        raise LoginError("Посилання для входу недійсне. Натисніть «Увійти через Telegram» на сайті ще раз.")
    if request.status != PENDING or request.expires_at <= _now():
        raise LoginError(
            "Це посилання для входу вже використане або застаріло "
            f"(діє {int(LOGIN_TTL.total_seconds() // 60)} хв). Натисніть «Увійти через Telegram» на сайті ще раз."
        )
    return request


async def open_request(link_token: str, telegram_id: int, username: str | None, first_name: str | None) -> tuple[int, str]:
    """Бот: людина відкрила посилання. Запит закріплюється за її акаунтом Telegram.

    Повертає (номер запиту, код перевірки) — бот показує код і кнопки.
    """
    async with db.session_factory() as session:
        request = _check_open(
            await session.scalar(
                select(LoginRequest).where(LoginRequest.token_hash == _hash(link_token)).with_for_update()
            )
        )
        user = await crud.get_or_create_user(session, telegram_id, username, first_name)
        if request.user_id is None:
            request.user_id = user.id
        elif request.user_id != user.id:
            raise LoginError("Це посилання для входу вже відкрито в іншому акаунті Telegram.")
        await session.commit()
        logger.info("Вхід на сайт: запит #%s відкрито в боті (user_id=%s)", request.id, user.id)
        return request.id, request.check_code


async def decide(request_id: int, telegram_id: int, confirm: bool) -> None:
    """Бот: людина натиснула «Підтвердити вхід» чи «Це не я»."""
    async with db.session_factory() as session:
        request = await session.scalar(select(LoginRequest).where(LoginRequest.id == request_id).with_for_update())
        user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
        if request is None or user is None or request.user_id != user.id:
            raise LoginError("Цей запит на вхід не ваш.")
        _check_open(request)
        request.status = CONFIRMED if confirm else REJECTED
        request.decided_at = func.now()
        await session.commit()
    logger.info("Вхід на сайт: запит #%s %s (user_id=%s)", request_id, "підтверджено" if confirm else "відхилено", user.id)


async def take(browser_secret: str | None) -> tuple[str, User | None]:
    """Сайт питає, чи підтверджено вхід. Лише браузер із правильним секретом.

    Повертає (стан, користувач): confirmed — видати сесію (запит стає used, повторно — ні);
    pending, rejected, expired, used, unknown — сесії немає.
    """
    if not browser_secret:
        return UNKNOWN, None
    async with db.session_factory() as session:
        request = await session.scalar(
            select(LoginRequest).where(LoginRequest.browser_hash == _hash(browser_secret)).with_for_update()
        )
        if request is None:
            return UNKNOWN, None
        if request.status in (REJECTED, USED):
            return request.status, None
        if request.expires_at <= _now():
            return EXPIRED, None
        if request.status == PENDING:
            return PENDING, None
        request.status = USED
        user = await session.get(User, request.user_id)
        await session.commit()
    logger.info("Вхід на сайт: запит #%s — сесію видано (user_id=%s)", request.id, user.id if user else None)
    return CONFIRMED, user
