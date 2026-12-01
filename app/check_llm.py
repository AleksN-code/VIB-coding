"""Перевірка, що Gemini API доступний: ключ, модель і перший запит.

Запуск (окремо від бота й API):
    docker compose run --rm api python -m app.check_llm

Сам ключ ніколи не друкується — лише чи він заданий.
"""

import os
import sys
import time

from dotenv import load_dotenv
from google import genai
from google.genai import errors

load_dotenv()

# gemini-2.5-flash з уроку новим користувачам уже недоступна (404) — Google радить 3.8 Flash
DEFAULT_MODEL = "gemini-3.8-flash"


def main() -> int:
    api_key = os.getenv("GEMINI_API_KEY")
    model = os.getenv("GEMINI_MODEL") or DEFAULT_MODEL

    if not api_key:
        print("❌ GEMINI_API_KEY не задано. Додайте його у файл .env і перезапустіть.")
        return 1
    print(f"✓ GEMINI_API_KEY задано (довжина {len(api_key)})")
    print(f"  модель: {model}")

    client = genai.Client(api_key=api_key)

    # 1. Які Flash-моделі доступні цьому ключу
    try:
        flash = sorted(
            m.name.removeprefix("models/")
            for m in client.models.list()
            if "flash" in m.name and "generateContent" in (m.supported_actions or [])
        )
    except errors.APIError as error:
        print(f"❌ Не вдалося отримати список моделей: {error.code} {error.status}")
        print("   Перевірте ключ у Google AI Studio (API Keys).")
        return 1
    print(f"✓ доступні Flash-моделі: {', '.join(flash[:8])}{' …' if len(flash) > 8 else ''}")
    if model not in flash:
        print(f"⚠️ Модель {model} не знайдена серед доступних — оберіть одну зі списку в GEMINI_MODEL.")

    # 2. Перший запит
    started = time.monotonic()
    try:
        response = client.models.generate_content(
            model=model,
            contents="Відповідай одним реченням українською: Gemini API працює?",
        )
    except errors.APIError as error:
        print(f"❌ Запит до {model} не вдався: {error.code} {error.status} — {error.message}")
        return 1
    print(f"✓ відповідь за {time.monotonic() - started:.1f} с: {response.text.strip()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
