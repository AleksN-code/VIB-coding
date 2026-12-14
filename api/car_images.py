"""Картинка моделі авто з Вікіпедії — для вкладки авто в адмінці.

Це загальне фото моделі (не конкретного авто користувача, покоління може не збігатися).
Якщо в авто є власне фото (з бота чи сайту), показується воно.

Безкоштовний відкритий API Вікіпедії, без ключа. Передаємо лише марку й модель.
"""

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

logger = logging.getLogger("api.car_images")

SEARCH_URL = "https://en.wikipedia.org/w/api.php"
# Правила Вікіпедії для автоматичних клієнтів: назва, версія й контакт (адреса сайту чи email).
# Без контакту запити з хмарних серверів (Render) Вікіпедія може блокувати, хоча з дому вони проходять.
SITE_URL = "https://" + (os.getenv("CANONICAL_HOST") or "car-finance.pp.ua").strip()
HEADERS = {"User-Agent": f"CarFinance/1.0 ({SITE_URL}) python-urllib"}

# Знайдене фото пам'ятаємо до перезапуску; «не вдалося» — лише RETRY_SECONDS, потім пробуємо знову.
# Раніше невдача (Вікіпедія не відповіла) запам'ятовувалась до перезапуску — і фото зникали надовго.
RETRY_SECONDS = 600
_found: dict[tuple[str, str], "CarImage | None"] = {}  # None — Вікіпедія відповіла, але фото немає
_failed_at: dict[tuple[str, str], float] = {}
_lock = threading.Lock()


@dataclass(frozen=True)
class CarImage:
    url: str  # саме зображення
    page_title: str  # сторінка Вікіпедії, звідки воно (для підпису й ліцензії)
    page_url: str


def find_car_image(brand: str, model: str) -> CarImage | None:
    """Головне зображення статті Вікіпедії про модель. Викликається в окремому потоці (asyncio.to_thread)."""
    key = (brand.strip().lower(), model.strip().lower())
    with _lock:
        if key in _found:
            return _found[key]
        if time.monotonic() - _failed_at.get(key, -RETRY_SECONDS) < RETRY_SECONDS:
            return None  # нещодавно не вдалося — не смикаємо Вікіпедію на кожен запит

    try:
        image = _search(brand, model)
    except Exception as error:  # Вікіпедія недоступна — просто без картинки, спробуємо пізніше
        detail = f"HTTP {error.code}" if isinstance(error, urllib.error.HTTPError) else type(error).__name__
        logger.warning("Вікіпедія недоступна для %s %s: %s — повтор через %s хв", brand, model, detail, RETRY_SECONDS // 60)
        with _lock:
            _failed_at[key] = time.monotonic()
        return None

    with _lock:
        _found[key] = image
        _failed_at.pop(key, None)
    return image


def _search(brand: str, model: str) -> CarImage | None:
    """Шукає статтю про модель і бере її головне зображення. Помилки мережі — назовні."""
    params = {
        "action": "query",
        "format": "json",
        "generator": "search",
        "gsrsearch": f"{brand} {model} car",
        "gsrlimit": 1,
        "prop": "pageimages",
        "piprop": "thumbnail",
        "pithumbsize": 640,
    }
    request = urllib.request.Request(f"{SEARCH_URL}?{urllib.parse.urlencode(params)}", headers=HEADERS)
    with urllib.request.urlopen(request, timeout=8) as response:
        data = json.load(response)

    pages = list((data.get("query") or {}).get("pages", {}).values())
    if not pages or "thumbnail" not in pages[0]:
        return None
    page = pages[0]

    # Пошук може повернути щось інше («Test Car» → «Kei car»): беремо картинку,
    # лише якщо в назві статті є і марка, і перше слово моделі
    title = page["title"].lower()
    if brand.lower().replace("-", " ") not in title.replace("-", " ") or model.split()[0].lower() not in title:
        return None

    page_url = "https://en.wikipedia.org/wiki/" + urllib.parse.quote(page["title"].replace(" ", "_"))
    return CarImage(url=page["thumbnail"]["source"], page_title=page["title"], page_url=page_url)
