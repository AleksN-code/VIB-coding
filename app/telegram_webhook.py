"""Бот на хостингу (Render): Telegram сам надсилає кожне оновлення на HTTPS-адресу сайту (webhook).

Локально бот сам питає Telegram «чи є нові повідомлення?» (polling, app/main.py).
На безкоштовному Render сервіс «засинає» без запитів, тож polling там не працює:
натомість сайт при старті реєструє в Telegram адресу WEBHOOK_PATH, і кожне повідомлення
приходить звичайним HTTPS-запитом — він же й «будить» сервіс. Обробники ті самі (app.main.dp).

Захист: Telegram додає до кожного запиту заголовок із секретом, який ми задали при реєстрації.
Секрет обчислюється з BOT_TOKEN — нової змінної не потрібно, а без токена його не вгадати.

Перевірити або вимкнути webhook (повернути бота на ПК):
    docker compose run --rm bot python -m app.telegram_webhook status
    docker compose run --rm bot python -m app.telegram_webhook off
"""

import asyncio
import hashlib
import hmac
import logging
import os
import sys

from aiogram import Bot
from aiogram.types import Update

logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/api/telegram/webhook"
TELEGRAM_CHECK_HEADER = "X-Telegram-Bot-Api-Secret-Token"


def webhook_secret(token: str) -> str:
    """Секрет для заголовка Telegram — похідний від токена бота (лише символи 0-9a-f)."""
    return hashlib.sha256(f"car-finance-telegram-webhook:{token}".encode()).hexdigest()


def public_url() -> str | None:
    """HTTPS-адреса сайту. Render сам задає RENDER_EXTERNAL_URL; PUBLIC_URL — щоб задати вручну."""
    url = (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    return url or None


class WebhookBot:
    """Бот, якому оновлення приносить сайт (endpoint WEBHOOK_PATH в api/main.py)."""

    def __init__(self, token: str) -> None:
        # Імпорт тут, а не вгорі: API підтягує код бота, лише коли бот справді працює через webhook
        from app import main as bot_app

        self._dp = bot_app.dp
        self._commands = bot_app.BOT_COMMANDS
        self.bot = Bot(token=token)
        self._secret = webhook_secret(token)
        self._tasks: set[asyncio.Task] = set()

    async def register(self, base_url: str) -> None:
        await self.bot.set_my_commands(self._commands)
        await self.bot.set_webhook(
            f"{base_url}{WEBHOOK_PATH}",
            secret_token=self._secret,
            allowed_updates=self._dp.resolve_used_update_types(),
        )
        logger.info("Бот працює через webhook: %s%s", base_url, WEBHOOK_PATH)

    def secret_ok(self, value: str | None) -> bool:
        return value is not None and hmac.compare_digest(value, self._secret)

    def accept(self, data: dict) -> None:
        """Прийняти оновлення й обробити у фоні: Telegram отримує відповідь одразу.

        Якщо відповідати довго (AI-чат думає секунди), Telegram вирішить, що запит не дійшов,
        і надішле те саме повідомлення ще раз.
        """
        update = Update.model_validate(data, context={"bot": self.bot})
        task = asyncio.create_task(self._process(update))
        self._tasks.add(task)  # тримаємо посилання, інакше задачу може прибрати збирач сміття
        task.add_done_callback(self._tasks.discard)

    async def _process(self, update: Update) -> None:
        try:
            await self._dp.feed_update(self.bot, update)
        except Exception:
            logger.exception("Помилка обробки оновлення Telegram id=%s", update.update_id)

    async def close(self) -> None:
        # Webhook не видаляємо: після перезапуску чи «сну» Render Telegram доставить усе, що чекало
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=10)
        await self.bot.session.close()


async def start() -> WebhookBot | None:
    """Увімкнути бота через webhook при старті сайту. Помилка не зупиняє сайт — лише бота."""
    token = os.getenv("BOT_TOKEN")
    if not token:
        logger.warning("BOT_TOKEN не задано — бот на цьому сервері не працює")
        return None
    base_url = public_url()
    if not base_url or not base_url.startswith("https://"):
        logger.error("Немає HTTPS-адреси сайту (RENDER_EXTERNAL_URL або PUBLIC_URL) — бот не працює")
        return None
    hook = WebhookBot(token)
    try:
        await hook.register(base_url)
    except Exception:
        logger.exception("Не вдалося зареєструвати webhook у Telegram — бот не працює")
        await hook.bot.session.close()
        return None
    return hook


async def _cli(command: str) -> None:
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise SystemExit("Не задано BOT_TOKEN.")
    bot = Bot(token=token)
    try:
        info = await bot.get_webhook_info()
        if command == "off":
            await bot.delete_webhook()
            print("Webhook вимкнено. Тепер бота можна запустити на ПК: docker compose restart bot")
            print("Увага: бот на Render знову увімкне webhook при наступному запуску сервісу.")
        elif info.url:
            print(f"Бот працює через webhook: {info.url}")
            print(f"Оновлень у черзі: {info.pending_update_count}")
            if info.last_error_message:
                print(f"Остання помилка доставки: {info.last_error_message}")
        else:
            print("Webhook вимкнено — бот працює на ПК (polling), якщо його запущено.")
    finally:
        await bot.session.close()


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd not in ("status", "off"):
        raise SystemExit("Використання: python -m app.telegram_webhook [status|off]")
    asyncio.run(_cli(cmd))
