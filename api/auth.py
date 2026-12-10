"""Вхід на сайт: через Telegram (кожен користувач) або паролем ADMIN_PASSWORD (запасний вхід адміністратора).

Ролі:
- користувач — увійшов через Telegram-бота (app/web_login.py); бачить і змінює лише свої
  авто, операції, AI-аналізи й дії AI — так само, як у боті;
- адміністратор — Telegram-акаунт зі списку ADMIN_TELEGRAM_IDS у .env або вхід за паролем
  ADMIN_PASSWORD; бачить і змінює все.

Сесія — cookie з прапорцем HttpOnly (JavaScript сторінки її не бачить) на 12 годин:
«коли закінчується.випадкове число.users.id.telegram_id.підпис». Підпис (HMAC) — ключем,
отриманим з ADMIN_PASSWORD: підробити сесію (наприклад, вписати чужий id) без пароля не можна,
а зміна пароля в .env скасовує всі видані сесії.

Хто адміністратор, перевіряється на кожному запиті за списком ADMIN_TELEGRAM_IDS, а не
записується в сесію: прибрали id зі списку й перезапустили API — прав адміністратора вже немає.

Сайт працює лише на цьому ПК (127.0.0.1). Перед публікацією в інтернет потрібен HTTPS
(і прапорець Secure для cookie).
"""

import hashlib
import hmac
import logging
import secrets
import time
from collections import deque
from dataclasses import dataclass

logger = logging.getLogger("api.auth")

COOKIE_NAME = "admin_session"
SESSION_SECONDS = 12 * 60 * 60  # сесія діє 12 годин
MIN_PASSWORD_LENGTH = 8
# На сервері в інтернеті (APP_ENV=production) — довший: з пароля береться ключ підпису сесій
PRODUCTION_MIN_PASSWORD_LENGTH = 16

# Захист від підбору: не більше MAX_FAILED невдалих спроб за FAILED_WINDOW секунд
MAX_FAILED = 5
FAILED_WINDOW = 60

_password: str | None = None
_problem: str | None = "Пароль адмінки ще не налаштовано."
_failed_at: deque[float] = deque()
_admin_ids: frozenset[int] = frozenset()


@dataclass(frozen=True)
class Session:
    """Хто увійшов. user_id і telegram_id — None для входу за паролем."""

    user_id: int | None
    telegram_id: int | None
    is_admin: bool

    @property
    def owner_id(self) -> int | None:
        """Межі даних для спільної логіки: None — усе (адміністратор), число — лише свої."""
        return None if self.is_admin else self.user_id

    @property
    def via_password(self) -> bool:
        return self.user_id is None


def parse_admin_ids(text: str | None) -> frozenset[int]:
    """ADMIN_TELEGRAM_IDS=111,222 → {111, 222}. Неправильні значення пропускаються (у лог — лише кількість)."""
    ids, bad = set(), 0
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        if part.isdigit():
            ids.add(int(part))
        else:
            bad += 1
    if bad:
        logger.warning("ADMIN_TELEGRAM_IDS: пропущено %s значень — потрібні числа через кому", bad)
    return frozenset(ids)


def configure(password: str | None, admin_ids: str | None = None, min_length: int = MIN_PASSWORD_LENGTH) -> None:
    """Читає налаштування під час старту API. Без пароля чи з закоротким вхід закрито для всіх:
    пароль потрібен і для підпису сесій входу через Telegram.

    min_length: на сервері в інтернеті — PRODUCTION_MIN_PASSWORD_LENGTH. Будь-хто з користувачів бота
    отримує підписану сесію і може на своєму комп'ютері перебирати паролі, щоб знайти ключ підпису, —
    короткий пароль так знаходять за секунди, а з ним і вхід адміністратора.
    """
    global _password, _problem, _admin_ids
    _password, _problem = None, None
    if not password:
        _problem = "Пароль адмінки не задано: додайте ADMIN_PASSWORD у файл .env і перезапустіть API."
    elif len(password) < min_length:
        _problem = f"Пароль адмінки (ADMIN_PASSWORD) закороткий: потрібно щонайменше {min_length} символів."
    else:
        _password = password
    _admin_ids = parse_admin_ids(admin_ids)

    if _problem:
        # Сам пароль у лог не пишемо — лише що з ним не так
        logger.error("Вхід на сайт закрито. %s", _problem)
    else:
        # Самі id у лог не пишемо — лише скільки адміністраторів
        logger.info("Вхід на сайт увімкнено: через Telegram і паролем; адміністраторів у Telegram: %s", len(_admin_ids))


def problem() -> str | None:
    """Чому вхід неможливий (пароль не налаштовано), або None — усе гаразд."""
    return _problem


def is_admin_telegram(telegram_id: int | None) -> bool:
    return telegram_id is not None and telegram_id in _admin_ids


def _signing_key() -> bytes:
    # Ключ підпису залежить від пароля: новий пароль — старі сесії недійсні
    return hashlib.sha256(b"car-finance-admin-session:" + _password.encode()).digest()


def _sign(payload: str) -> str:
    return hmac.new(_signing_key(), payload.encode(), hashlib.sha256).hexdigest()


def too_many_attempts() -> bool:
    """Чи заблоковано вхід через забагато невдалих спроб за останню хвилину."""
    now = time.monotonic()
    while _failed_at and now - _failed_at[0] > FAILED_WINDOW:
        _failed_at.popleft()
    return len(_failed_at) >= MAX_FAILED


def check_password(password: str) -> bool:
    """Порівняння за сталий час (compare_digest): з часу відповіді не вгадати, скільки символів збіглося."""
    if _password is None:
        return False
    ok = hmac.compare_digest(password.encode(), _password.encode())
    if not ok:
        _failed_at.append(time.monotonic())
        logger.warning("Невдала спроба входу паролем")
    return ok


def new_session(user_id: int | None = None, telegram_id: int | None = None) -> str:
    """Підписаний токен сесії. Без user_id — вхід за паролем (адміністратор)."""
    payload = f"{int(time.time()) + SESSION_SECONDS}.{secrets.token_hex(8)}.{user_id or 0}.{telegram_id or 0}"
    return f"{payload}.{_sign(payload)}"


def read_session(token: str | None) -> Session | None:
    """Сесія з cookie — або None, якщо її немає, вона підроблена чи закінчилась."""
    if not token or _password is None:
        return None
    try:
        expires, nonce, user, telegram, signature = token.split(".")
        expires_at, user_id, telegram_id = int(expires), int(user), int(telegram)
    except ValueError:
        return None
    if not hmac.compare_digest(signature, _sign(f"{expires}.{nonce}.{user}.{telegram}")):
        return None
    if expires_at <= time.time():
        return None
    if user_id == 0:
        return Session(user_id=None, telegram_id=None, is_admin=True)
    return Session(user_id=user_id, telegram_id=telegram_id, is_admin=is_admin_telegram(telegram_id))
