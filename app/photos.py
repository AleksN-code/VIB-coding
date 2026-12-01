"""Обробка фото авто перед збереженням у базі — спільна для бота й web-адмінки.

Що робимо з будь-яким фото (з телефона, з Telegram, із сайту):
1. перевіряємо, що це справді картинка (JPEG, PNG або WebP) і не завелика;
2. повертаємо за орієнтацією з телефона (EXIF Orientation) — щоб фото не лежало «на боці»;
3. зменшуємо до MAX_SIDE пікселів по довшій стороні;
4. зберігаємо як новий JPEG — без EXIF, тобто без моделі телефона, дати й ГЕОЛОКАЦІЇ,
   де зроблено знімок (фото потрапляє в базу й на сайт, тож зайвого в ньому бути не повинно).
"""

import io
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

from app.errors import ValidationError

MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 МБ — більше телефонне фото не буває
MAX_SIDE = 1600  # пікселів по довшій стороні: чітко на екрані, ~200–400 КБ
JPEG_QUALITY = 85
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP", "MPO"}  # MPO — «подвійні» JPEG з деяких камер

# Захист від «бомби»: крихітний файл, що розпаковується в гігантську картинку
Image.MAX_IMAGE_PIXELS = 60_000_000


@dataclass
class ProcessedPhoto:
    content: bytes
    content_type: str
    width: int
    height: int


def process_photo(data: bytes) -> ProcessedPhoto:
    """Перевіряє й стискає фото. Кидає ValidationError з поясненням для людини."""
    if not data:
        raise ValidationError("Файл порожній — оберіть фото авто.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValidationError("Фото завелике: максимум 15 МБ.")

    try:
        with Image.open(io.BytesIO(data)) as probe:
            image_format = probe.format
            probe.verify()  # перевірка цілісності файлу
        if image_format not in ALLOWED_FORMATS:
            raise ValidationError("Підтримуються фото у форматі JPEG, PNG або WebP.")
        # verify() «витрачає» файл — відкриваємо ще раз для обробки
        with Image.open(io.BytesIO(data)) as image:
            image = ImageOps.exif_transpose(image)
            image = image.convert("RGB")  # прозорість PNG і т. ін. — у звичайне RGB для JPEG
            image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            # Новий файл без exif= — службові дані й геолокація не зберігаються
            image.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True)
            return ProcessedPhoto(out.getvalue(), "image/jpeg", image.width, image.height)
    except ValidationError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
        raise ValidationError("Це не схоже на фото: оберіть файл JPEG, PNG або WebP.") from error
