"""Помилки дій з авто й операціями — спільні для Telegram-бота і web-адмінки.

Текст помилки написаний для людини: бот показує його в чаті,
backend API — у JSON-відповіді, а React — на екрані.
"""


class AppError(Exception):
    """Дію не виконано. `message` — пояснення для користувача."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class ValidationError(AppError):
    """Неправильні дані: сума, дата, валюта, рік, VIN тощо. (API: 422)"""


class NotFoundError(AppError):
    """Авто, операцію чи категорію не знайдено — або вона чужа. (API: 404)"""


class ConflictError(AppError):
    """Дані правильні, але суперечать уже записаним: другий продаж авто, VIN уже є. (API: 409)"""


class RateUnavailableError(AppError):
    """Курс НБУ отримати не вдалося — операцію без правильного курсу не записуємо. (API: 503)"""


class AiUnavailableError(AppError):
    """AI-аналіз зараз неможливий: немає ключа, модель перевантажена чи не відповіла. (API: 503)"""


class AiQuotaError(AppError):
    """Вичерпано ліміт безкоштовних запитів до Gemini — потрібно зачекати. (API: 429)"""


class AiBadResponseError(AppError):
    """Модель повернула відповідь, яка не пройшла перевірку (не та структура, вигадані категорії). (API: 502)"""


class AiBusyError(AppError):
    """Аналіз цих даних уже виконується або AI-чат ще відповідає — повтор заблоковано. (API: 409)"""


class RateLimitError(AppError):
    """Забагато повідомлень в AI-чат за хвилину — потрібно трохи зачекати. (API: 429)"""
